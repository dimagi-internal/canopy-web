"""canopy-web opens, refreshes and revokes a sealed connection itself, through its KMS key.

The spec's "canopy-web using a token" and "Disconnecting". While the owner's switch is on
(`Connection.server_use`), a connection's envelopes name canopy-web as one more `device` recipient
(`recipients.server_recipient`). `access_token` then answers from, in order:

1. this process's cache, kept 5 minutes at most, never past the token's life, keyed by the
   access envelope's digest, so anything written since is a miss; a token `forget` marked spent
   (the row's expiry, read fresh) is a miss on every process, not only the one that forgot it;
2. the access envelope, opened through `server_key.derive`, when it has a minute left;
3. a refresh, under the one lease machines take (`tokens`), written back under the same
   compare-and-swap. A lease someone else holds is waited for, up to 30 s, without a lock.

ORDER, for every refresh: take the lease (it commits); open, and check KMS can still seal to today's
recipients, since a rotation can't be taken back; refresh, holding nothing; seal and compute the MACs,
holding nothing; write under the row lock with compare-and-swap. A KMS or provider call never runs
in a transaction or under a row lock. A conflict re-reads the row and seals again with the token already
in hand. A rotated refresh token exists only here until it is stored, so its write keeps trying, as
the CLI's does, for `ROTATED_WRITE_SECONDS` across KMS, database and conflict failures, and the
provider is never asked twice.

WHAT IS OPENED IS CHECKED, as a machine checks it (`orchestrator/connections/trust.py`): the writer's
MAC verifies and the writer is the owner, canopy-web, or a device the statement vouches for; the
plaintext is exactly the contract's fields, for this row's owner key, account and app's client; and
a host it names passes the provider's rules, so no other host is ever called. The one envelope with
no writer is canopy-web's own first seal: `sealed_sig` None on a row never shared (`unshared`, or
`revoking` once it is disconnected). A plaintext is rewritten with only `refresh_token` changed, so
`owner_key` and `statement_floor` stay what was opened.

Exceptions are `services.ConnectionError`s with a fixed sentence, or `server_key.Unavailable`. None
carries a token, and none is chained from an exception that may (`from None`), since a decode error
keeps its input. Nothing here logs a token or a derived secret.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote, quote_plus

from django.core.cache import cache
from django.db import Error as DatabaseFailure
from django.db import connection, transaction
from django.utils import timezone

from apps.agents.credentials import vault_engine, zk_seal
from apps.agents.credentials.zk import ZkError
from apps.harness import device_keys

from . import providers, server_key, server_key_rsa, services, tokens, wire, wire_v3
from . import recipients as rcpt
from .models import Connection
from .wire import WireError

NAME = "canopy-web"
#: A token is cached this long at most, and handed out with this much life left at least.
CACHE_SECONDS, MIN_LIFE_SECONDS = 300, 60
CACHE_SIZE = 512
#: How long a caller waits for another holder's write, and how often it looks.
WAIT_SECONDS, POLL_SECONDS = 30, 1
#: How long a write keeps trying when it holds the only copy of a rotated token, and its pauses:
#: the CLI's budget (`orchestrator/connections/access.py`).
ROTATED_WRITE_SECONDS, RETRY_SECONDS, RETRY_MAX_SECONDS = 90, 2, 15
#: How often a provider's refusal of a token may force a refresh, per connection.
FORCED_REFRESH_SECONDS = 60
_KV = 0
_REFRESH_KEYS = frozenset({"v", "provider", "refresh_token", "client_id", "login_host", "instance_url", "account_id",
                           "owner_key", "issued_at", "scopes", "statement_floor"})
_ACCESS_KEYS = frozenset({"v", "access_token", "expires_at", "instance_url", "account_id", "scope", "owner_key",
                          "statement_floor"})
#: What a write-back says when the row moved under it: read it again and try once more.
_STALE = frozenset({"zk_value_changed", "foreign_reader", "zk_rewrap_required", "bad_writer_sig"})
#: A revoke answered with one of these found nothing left to revoke, which is what was wanted.
_ALREADY_DEAD = frozenset({"invalid_token", "invalid_grant"})
_DETAIL_MAX = 300
#: What `try_revoke` did: ended it at the provider, or only saw the row go.
REVOKED, GONE = "revoked", "gone"

_sleep = time.sleep
_now = time.time
_monotonic = time.monotonic

logger = logging.getLogger(__name__)


#: A usable token, where to use it, and the digest of the access envelope it came from (`providers.Access`, kept
#: there so a provider's `check_browser_token` can return one).
Access = providers.Access


class ServerUseOff(services.ConnectionError):  # noqa: N818 — the name is the interface
    """canopy-web may not use this connection: the switch is off, its key isn't set up, or what is
    stored isn't sealed to it."""

    code = "server_use_off"

    def __init__(self, message: str = "", *, why: str = "off") -> None:
        super().__init__("", message or "canopy-web isn't allowed to use this connection.")
        #: "off", "limited", "no_key" or "not_sealed". Who can fix each depends on who is asking, so
        #: the sentence for a person is `call_service`'s; there is no switch on the last three.
        self.why = why


class Waiting(services.ConnectionError):  # noqa: N818 — the name is the interface
    """Another holder's lease outlasted the wait."""

    code = "waiting"

    def __init__(self, message: str = "") -> None:
        super().__init__("", message or "Another machine is refreshing this connection; try again in a moment.")


class Refused(services.ConnectionError):  # noqa: N818 — a kind of ConnectionError
    """What is stored failed a check a machine would refuse it for, or could not be written. The
    sentence is fixed; the reason is recorded as `server_refused`, never a value from the envelope."""

    code = "server_refused"

    def __init__(self, message: str = "") -> None:
        super().__init__("", message or "canopy-web could not trust what it holds for this connection.")


# ---- the cache ---------------------------------------------------------------------------

_cache_lock = threading.Lock()
#: {connection id: (access digest, token, instance url, expires at, cached at)}, oldest use first.
_cache: OrderedDict[object, tuple[str, str, str, float, float]] = OrderedDict()


def _forget_all() -> None:
    with _cache_lock:
        _cache.clear()


def _forget(connection_id) -> None:
    with _cache_lock:
        _cache.pop(connection_id, None)


def forget(conn: Connection, digest: str) -> bool:
    """The provider refused the token whose access envelope has `digest` (`Access.digest`): its
    session ended before its stored expiry said it would. True when it is worth asking `access` again.

    If something newer is stored, another request or a machine already refreshed: that one is left
    alone, and no refresh is spent. Otherwise this forces one, at most once a minute per connection, by
    marking what is stored as spent, or `access` would open the same dead token from the envelope. A
    machine reading this row sees the expiry too. False when this minute's refresh has been used: the
    provider refused a token it was just given, and asking it again would only repeat that."""
    with _cache_lock:
        hit = _cache.get(conn.pk)
        if hit is not None and hit[0] == digest:
            del _cache[conn.pk]
    stored = Connection.objects.filter(pk=conn.pk).values_list("access_sealed", flat=True).first()
    if stored is None or vault_engine.value_digest(stored) != digest:
        return True
    if not cache.add(f"connections:forced_refresh:{conn.pk}", 1, timeout=FORCED_REFRESH_SECONDS):
        return False
    now = timezone.now()
    Connection.objects.filter(pk=conn.pk, access_sealed=stored, access_expires_at__gt=now).update(
        access_expires_at=now)
    return True


def _remember(connection_id, digest: str, token: str, instance_url: str, expires_at: float) -> None:
    now = _now()
    with _cache_lock:
        for key in [k for k, hit in _cache.items() if hit[3] <= now or now - hit[4] >= CACHE_SECONDS]:
            del _cache[key]
        _cache[connection_id] = (digest, token, instance_url, expires_at, now)
        _cache.move_to_end(connection_id)
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)


def _cached(conn: Connection) -> Access | None:
    digest = vault_engine.value_digest(conn.access_sealed)
    now = _now()
    with _cache_lock:
        hit = _cache.get(conn.pk)
        if hit is None or not digest or hit[0] != digest:
            return None
        # The row's own expiry too: `forget` on any process marks the stored token spent there,
        # and the row is read fresh on every `access`, so every process's cache sees it.
        spent = conn.access_expires_at is not None and conn.access_expires_at.timestamp() - now <= MIN_LIFE_SECONDS
        if spent or hit[3] - now <= MIN_LIFE_SECONDS or now - hit[4] >= CACHE_SECONDS:
            del _cache[conn.pk]
            return None
        _cache.move_to_end(conn.pk)
        return Access(hit[1], hit[2], hit[0])


# ---- what is opened is checked -----------------------------------------------------------

def _row(pk) -> Connection:
    """The row as stored now, with no lock. NotConnected when it is gone."""
    row = (Connection.objects.select_related("app__workspace", "agent__workspace", "user").filter(pk=pk).first())
    if row is None:
        raise services.NotConnected("This connection is no longer connected.")
    return row


def _connect_again(kind, what: str):
    """An error whose cure is connecting again. `what` says what is wrong and no more, because who can
    connect it depends on who is asking: `call_service` adds that for a person at a screen."""
    exc = kind(f"{what} Whoever holds it must connect it again.")
    exc.what = what
    return exc


def _refused(row: Connection, reason: str) -> Refused:
    """`reason` is a fixed phrase of this module's, never a value out of an envelope."""
    services.record(services.Subject.of(row), "server_refused", warn=True, reason=reason)
    return _connect_again(Refused, "canopy-web could not trust what it holds for this connection.")


def _writer_accepted(row: Connection, by: dict, me: str) -> bool:
    if by["kind"] == "member":
        return by["target"] == row.owner_user_id and device_keys.thumbprint(by["public_jwk"]) == row.owner_key
    # By the statement, never today's recipients: a box that wrote this and has since stopped running
    # the agent is still provable, as it is to a machine, or nobody could open what it wrote.
    return by["target"] == me or rcpt._writer_provable(row, {"by": by})


def _is_v3(value) -> bool:
    return isinstance(value, str) and value.startswith(zk_seal.SEALED_V3_PREFIX)


def _me(row: Connection) -> str:
    """canopy-web's target in `row`'s envelopes: its RSA recipient key's kid in a v3 (`zks3`) row,
    else its P-256 key's thumbprint. `server_key.Unavailable` when that key can't be read."""
    return server_key_rsa.kid(server_key_rsa.RECIPIENT) if _is_v3(row.sealed) else server_key.thumbprint()


def _key_available(row: Connection) -> bool:
    return server_key_rsa.available() if _is_v3(row.sealed) else server_key.available()


def _check_writer_v3(row: Connection, value: str, sig, name: str, me: str) -> None:
    """Connections v3 §4: a writer SIGNATURE, which canopy-web verifies with the writer's public key
    (no KMS call), by a writer the v3 statement allows."""
    if not (_is_v3(value) and wire_v3.is_v3_sig(sig)):
        raise _refused(row, f"{name} mixes a v1 and a v3 writer")
    try:
        wire_v3.check_writer_sig(value, sig)
    except WireError:
        raise _refused(row, f"{name} has a malformed writer") from None
    signer = server_key_rsa.kid(server_key_rsa.SIGNER)
    if not rcpt.writer_provable_v3(row, sig["by"], server_kid=me, server_signer_kid=signer):
        raise _refused(row, f"{name} was written by someone the statement does not allow")
    if not wire_v3.writer_verifies(value, sig, binding=row.binding, name=name, kind="device", target=me):
        raise _refused(row, f"{name} has a writer signature that does not verify")


def _check_writer(row: Connection, value: str, sig, name: str, me: str) -> None:
    if sig is None:
        if name == wire.REFRESH_NAME and row.state in (Connection.UNSHARED, Connection.REVOKING):
            return  # canopy-web's own first seal: a row never shared, or that one being disconnected
        raise _refused(row, f"{name} has no writer")
    if _is_v3(value) or wire_v3.is_v3_sig(sig):
        _check_writer_v3(row, value, sig, name, me)
        return
    try:
        wire.check_writer_sig(value, sig)
    except WireError:
        raise _refused(row, f"{name} has a malformed writer") from None
    if not _writer_accepted(row, sig["by"], me):
        raise _refused(row, f"{name} was written by someone the statement does not allow")
    z = server_key.derive(sig["by"]["public_jwk"])
    if not wire.mac_verifies(value, sig, binding=row.binding, name=name, kind="device", target=me, z=z):
        raise _refused(row, f"{name} has a writer MAC that does not verify")


def _open(row: Connection, value: str, sig, name: str, me: str, keys: frozenset) -> dict:
    _check_writer(row, value, sig, name, me)
    try:
        if _is_v3(value):  # canopy-web's entry is rsa-oaep-4096 to its recipient key: KMS Decrypt
            ops = server_key_rsa.key_ops()
            text = zk_seal.open_for(value, agent_id=row.binding, name=name, kv=_KV, kind="device", target=me,
                                    decrypt=ops.decrypt, own_jwk=ops.jwk)
        else:
            text = zk_seal.open_for(value, agent_id=row.binding, name=name, kv=_KV, kind="device", target=me,
                                    derive=server_key.derive)
        plain = json.loads(text)
    except (ZkError, ValueError):
        raise _refused(row, f"{name} does not open") from None
    if not isinstance(plain, dict) or set(plain) != keys or plain["v"] != 1:
        raise _refused(row, f"{name} does not have the contract's fields")
    if plain["owner_key"] != row.owner_key or not row.owner_key:
        raise _refused(row, f"{name} names another owner key")
    if plain["account_id"] != row.account_id:
        raise _refused(row, f"{name} is for another account")
    floor = plain["statement_floor"]
    if type(floor) is not int or floor < 0 or (row.statement or {}).get("version", 0) < floor:
        raise _refused(row, f"{name} requires a newer statement than the one stored")
    return plain


def _checked_hosts(row: Connection, name: str, **hosts) -> None:
    try:
        providers.for_app(row.app).check_sealed_hosts(**hosts)
    except (providers.ProviderError, providers.UnknownProvider):
        raise _refused(row, f"{name} names a host the provider's rules do not allow") from None


def _open_access(row: Connection, me: str) -> dict:
    plain = _open(row, row.access_sealed, row.access_sig, wire.ACCESS_NAME, me, _ACCESS_KEYS)
    token, expires = plain["access_token"], plain["expires_at"]
    if (not isinstance(token, str) or not token or type(expires) is not int
            or not isinstance(plain["instance_url"], str)):
        raise _refused(row, "access has no usable token, expiry or instance")
    _checked_hosts(row, "access", instance_url=plain["instance_url"])
    return plain


def _open_refresh(row: Connection, me: str) -> dict:
    plain = _open(row, row.sealed, row.sealed_sig, wire.REFRESH_NAME, me, _REFRESH_KEYS)
    if plain["provider"] != row.provider:
        raise _refused(row, "refresh is for another provider")
    if plain["client_id"] != row.app.client_id:
        raise _refused(row, "refresh was issued to another client")
    if not isinstance(plain["refresh_token"], str) or not plain["refresh_token"]:
        raise _refused(row, "refresh has no refresh token")
    if not isinstance(plain["login_host"], str) or not isinstance(plain["instance_url"], str):
        raise _refused(row, "refresh names no host")
    if not isinstance(plain["scopes"], str):
        raise _refused(row, "refresh has no scopes")
    _checked_hosts(row, "refresh", login_host=plain["login_host"], instance_url=plain["instance_url"])
    return plain


# ---- using a token -------------------------------------------------------------------------

def _usable(row: Connection) -> None:
    """Anything that stops canopy-web using `row`, before a key is read."""
    if row.state == Connection.REVOKING:
        raise services.NotConnected("This connection is being disconnected.")
    if row.needs_reconnect:
        title = tokens._title(row)
        raise _connect_again(services.NotConnected, f"This {title} connection no longer works.")
    if not _key_available(row):
        raise ServerUseOff(why="no_key")
    if row.limited:
        raise ServerUseOff(why="limited")
    if not row.server_use:
        raise ServerUseOff()


def _v3_names_me(row: Connection, me: str) -> bool:
    """A v3 row may be opened by canopy-web while its v3 statement names both its keys."""
    st = row.statement or {}
    return (row.server_use and wire_v3.is_v3_statement(st) and st.get("canopy_web") == me
            and st.get("canopy_web_signer") == server_key_rsa.kid(server_key_rsa.SIGNER))


def _sealed_to_me(row: Connection, me: str) -> None:
    named = _v3_names_me(row, me) if _is_v3(row.sealed) else rcpt.server_recipient(row) is not None
    if ("device", me) not in zk_seal.sealed_targets(row.sealed) or not named:
        raise ServerUseOff("What is stored for this connection isn't sealed so that canopy-web can open it.",
                           why="not_sealed")


def _live_access(row: Connection, me: str) -> Access | None:
    """The stored access token when it is worth opening: sealed to canopy-web, a minute left."""
    if (not row.access_sealed or row.access_expires_at is None
            or ("device", me) not in zk_seal.sealed_targets(row.access_sealed)
            or row.access_expires_at.timestamp() - _now() <= MIN_LIFE_SECONDS):
        return None
    plain = _open_access(row, me)
    if plain["expires_at"] - _now() <= MIN_LIFE_SECONDS:
        return None
    digest = vault_engine.value_digest(row.access_sealed)
    _remember(row.pk, digest, plain["access_token"], plain["instance_url"], plain["expires_at"])
    return Access(plain["access_token"], plain["instance_url"], digest)


def _lease_is_live(row: Connection) -> bool:
    return (row.lease_id is not None and row.lease_expires_at is not None
            and row.lease_expires_at > timezone.now())


def access_token(conn: Connection, *, sleep=None) -> tuple[str, str]:
    """`(access token, instance_url)` for `conn`: `access`, for a caller who won't need `forget`."""
    got = access(conn, sleep=sleep)
    return got.token, got.instance_url


def access(conn: Connection, *, sleep=None) -> Access:
    """The token for `conn`, with at least a minute left, and which envelope it came from.

    Raises `services.NotConnected` (gone, being disconnected, or a refresh was refused for good),
    `ServerUseOff`, `Waiting` (another holder's lease outlasted 30 s), `server_key.Unavailable`, or
    another `services.ConnectionError`: `Refused` for what fails a machine's checks, `NotConfigured`,
    `provider_error`, `provider_unavailable`. `sleep`: how to wait a second, for a test. Never hold
    a transaction around this: it calls KMS and the provider."""
    sleep = sleep or _sleep
    row = _row(conn.pk)
    _usable(row)
    hit = _cached(row)
    if hit is not None:
        return hit
    me = _me(row)
    writer = tokens.Writer(me, NAME, refreshed="server_refreshed")
    for polled in range(WAIT_SECONDS + 1):
        if polled:
            sleep(POLL_SECONDS)
            row = _row(conn.pk)
            _usable(row)
        _sealed_to_me(row, me)
        answer = _live_access(row, me)
        if answer is None and not _lease_is_live(row):
            answer = _refreshed(row, writer, sleep)
        if answer is not None:
            return answer
    raise Waiting()


@dataclass
class _Lease:
    """The lease this refresh holds. Renewing a lease that lapsed can give a new id, and only the
    current one can write or release it."""

    id: object


def _refreshed(row: Connection, writer: tokens.Writer, sleep) -> Access | None:
    """Take the lease and refresh. None when another holder got there first, or took over since:
    wait for its write. A rotated refresh token exists only here until it is stored, so if that fails
    the lease stays held, and its expiry says what may be lost (`lease_expired_unwritten`); if the
    row was disconnected meanwhile it is revoked instead (`_revoke_rotated`)."""
    pk = row.pk
    try:
        lease = _Lease(tokens.take_lease(row, writer)["lease_id"])
    except WireError as e:
        if e.code == "lease_held":
            return None
        raise _write_refused(row, e) from None
    except Connection.DoesNotExist:
        raise services.NotConnected("This connection is no longer connected.") from None
    keep_lease = False
    try:
        row = _row(pk)  # only now can no earlier holder land a rotation
        _usable(row)
        answer = _live_access(row, writer.jkt)
        if answer is not None:
            return answer
        plain = _open_refresh(row, writer.jkt)
        p = services._configured(row.app)
        _check_can_seal(row, writer.jkt)
        try:
            token = p.refresh(plain["refresh_token"])
        except providers.ProviderError as e:
            raise _refresh_refused(row, writer, lease.id, plain["refresh_token"], e) from None
        rotated = bool(token.refresh_token) and token.refresh_token != plain["refresh_token"]
        keep_lease = rotated
        try:
            answer = _written_back(row, plain, token, rotated, writer, lease, sleep)
        except services.NotConnected:  # the row went while this was being written
            if rotated:
                _revoke_rotated(row, p, token.refresh_token)
            raise
        except WireError as e:
            if rotated and e.code == "revoking":
                _revoke_rotated(row, p, token.refresh_token)
            raise _write_refused(row, e) from None
        except ZkError:
            raise _refused(row, "the envelope could not be sealed") from None
        keep_lease = False
        return answer
    finally:
        if not keep_lease:
            _release(row, writer, lease.id)


def _check_can_seal(row: Connection, me: str) -> None:
    """Before the refresh: a rotating provider's refresh can't be taken back, so what is about to be
    needed to store its answer is checked first. An outage then fails here, with nothing lost."""
    rs = _write_recipients(row)
    if not 1 <= len(rs) <= zk_seal.MAX_RECIPIENTS or ("device", me) not in {(r[0], r[1]) for r in rs}:
        raise _refused(row, "there is nobody the new token could be sealed to")
    if _is_v3(row.sealed):
        # Both RSA keys readable: the recipient key is sealed to, the signing key signs the write.
        server_key_rsa.public_jwk(server_key_rsa.RECIPIENT)
        server_key_rsa.public_jwk(server_key_rsa.SIGNER)
        return
    server_key.derive(server_key.public_jwk())


def _release(row: Connection, writer: tokens.Writer, lease_id) -> None:
    try:
        tokens.release_lease(row, writer, lease_id)
    except Connection.DoesNotExist:
        pass


def _write_refused(row: Connection, e: WireError) -> services.ConnectionError:
    if e.code == "revoking":
        return services.NotConnected("This connection is being disconnected.")
    return _refused(row, f"the write-back was refused: {e.code}")


def _scrubbed(text: str, secrets: tuple[str, ...]) -> str:
    """A provider's own words, without what was sent to it, one printable line."""
    for s in secrets:
        if s:
            for spelled in (s, quote(s, safe=""), quote_plus(s)):
                text = text.replace(spelled, "[redacted]")
    return re.sub(r"[^\x20-\x7e]", " ", text)[:_DETAIL_MAX]


def _refresh_refused(row: Connection, writer: tokens.Writer, lease_id, refresh_token: str,
                     e: providers.ProviderError) -> services.ConnectionError:
    """What a refused refresh becomes, recorded as a machine's report of it is
    (`tokens.mark_reconnect_required`). Only `invalid_grant` marks the connection."""
    secrets = (refresh_token, row.app.client_secret)
    code = _scrubbed(services._error_code(e), secrets)
    try:
        tokens.mark_reconnect_required(row, writer, lease_id, code, _scrubbed(str(e), secrets))
    except (WireError, Connection.DoesNotExist):  # the lease went elsewhere meanwhile, or the row did
        pass
    _forget(row.pk)
    title = tokens._title(row)
    if isinstance(e, providers.ProviderUnavailable):
        return services.ConnectionError("provider_unavailable", f"{title} could not be reached; try again.")
    if code == tokens.INVALID_GRANT:
        return _connect_again(services.NotConnected, f"{title} refused this connection's refresh token.")
    return services.ConnectionError("provider_error", f"{title} refused the refresh.")


def _write_recipients(row: Connection) -> list[tuple]:
    """Who a write reaches: everyone `recipients` names. While `unshared` that is only who already
    holds it, since the statement a reconnect kept decides nothing and its machines must not
    get the new token until the owner shares again. A v3 row's are `recipients_v3`, each
    `(kind, target, public JWK, alg)`."""
    everyone = rcpt.recipients_v3(row) if rcpt.is_v3(row) else rcpt.recipients(row)
    if row.state != Connection.UNSHARED:
        return everyone
    held = zk_seal.sealed_targets(row.sealed)
    return [r for r in everyone if (r[0], r[1]) in held]


def _once_each(derive):
    """`derive`, asked once per key across the envelopes of one write: one KMS call per recipient.
    What it holds goes with the write."""
    seen: dict[tuple[str, str], bytes] = {}

    def once(jwk: dict) -> bytes:
        k = (jwk["x"], jwk["y"])
        if k not in seen:
            seen[k] = derive(jwk)
        return seen[k]

    return once


def _seal(row: Connection, name: str, plain: dict, rs: list, expect: str, me: str, derive) -> tuple[str, dict]:
    if _is_v3(row.sealed):
        return _seal_v3(row, name, plain, rs, expect, me)
    value = zk_seal.seal_to(json.dumps(plain, separators=(",", ":")), agent_id=row.binding, name=name, kv=_KV,
                            recipients=rs)
    sig = wire.writer_sig(value, binding=row.binding, name=name, expect=expect, by_kind="device", by_target=me,
                          public_jwk=server_key.public_jwk(), keys={(k, t): j for k, t, j in rs}, derive=derive)
    return value, sig


def _seal_v3(row: Connection, name: str, plain: dict, rs: list, expect: str, me: str) -> tuple[str, dict]:
    """Connections v3 §2 and §4: a `zks3` value with an entry per recipient by its own alg (RSA-OAEP to
    every RSA key, `ecdh-es` to a machine with none yet), and canopy-web's writer signature: `by` its
    recipient kid with its SIGNING key's public JWK, signed `rsa-pss-4096` by KMS `Sign`
    (RSASSA_PSS_SHA_256 over the SHA-256 digest of the message)."""
    value = zk_seal.seal_to_v3(json.dumps(plain, separators=(",", ":")), agent_id=row.binding, name=name, kv=_KV,
                               recipients=rs)
    sig = wire_v3.writer_sig(value, binding=row.binding, name=name, expect=expect, by_kind="device", by_target=me,
                             public_jwk=server_key_rsa.public_jwk(server_key_rsa.SIGNER), sign=server_key_rsa.sign)
    return value, sig


def _write_once(row: Connection, plain: dict, token: providers.TokenResponse, rotated: bool, writer: tokens.Writer,
                lease_id) -> tuple[str, int]:
    """Seal and MAC holding nothing, then store under the row lock. Returns what was written."""
    scope = token.raw.get("scope")
    expires_at = int(token.expires_at.timestamp())
    access = {"v": 1, "access_token": token.access_token, "expires_at": expires_at,
              "instance_url": plain["instance_url"], "account_id": plain["account_id"],
              "scope": scope if isinstance(scope, str) and scope else plain["scopes"],
              "owner_key": plain["owner_key"], "statement_floor": plain["statement_floor"]}
    rs = _write_recipients(row)
    derive = None if _is_v3(row.sealed) else _once_each(server_key.derive)
    access_sealed, access_sig = _seal(row, wire.ACCESS_NAME, access, rs, vault_engine.value_digest(row.access_sealed),
                                      writer.jkt, derive)
    sealed = sealed_sig = None
    if rotated:
        sealed, sealed_sig = _seal(row, wire.REFRESH_NAME, {**plain, "refresh_token": token.refresh_token}, rs,
                                   row.sealed_digest, writer.jkt, derive)
    tokens.write_back(row, device_key=writer, lease_id=lease_id, access_sealed=access_sealed, access_sig=access_sig,
                      access_expires_at=datetime.fromtimestamp(expires_at, UTC), expect=row.sealed_digest,
                      rotated=rotated, sealed=sealed, sealed_sig=sealed_sig)
    return access_sealed, expires_at


def _attempts(rotated: bool, sleep):
    """One more try each time round. With no rotation, one retry at once: the stored refresh token
    still works, so nothing is at stake. With one, the CLI's budget, backing off."""
    yield
    if not rotated:
        yield
        return
    deadline = _monotonic() + ROTATED_WRITE_SECONDS
    pause = RETRY_SECONDS
    while (left := deadline - _monotonic()) > 0:
        sleep(min(pause, left))
        pause = min(pause * 2, RETRY_MAX_SECONDS)
        yield


def _written_back(row: Connection, plain: dict, token: providers.TokenResponse, rotated: bool, writer: tokens.Writer,
                  lease: _Lease, sleep) -> Access | None:
    """`Access` once stored, keeping `lease` renewed. A row that moved is read again
    and sealed again: only the floor and recipients change. With a rotated token in hand, a KMS or
    database failure or a lease someone else holds is tried again too. None when this write no longer
    applies: without a rotation the lease went elsewhere; or a reconnect replaced the refresh token this
    one came from. Out of tries, `server_write_failed` and `Refused`; the caller keeps a rotated lease.
    `_no_longer_a_recipient` says what happens when the row moved beyond canopy-web's reach."""
    used, last = plain["refresh_token"], ""
    reread = False
    for _ in _attempts(rotated, sleep):
        try:
            if not connection.in_atomic_block:  # a connection the last failure killed stays dead otherwise
                connection.close_if_unusable_or_obsolete()
            if reread:
                row = _row(row.pk)
                if rotated and ("device", writer.jkt) not in zk_seal.sealed_targets(row.sealed):
                    return _no_longer_a_recipient(row, writer, lease)
                plain = _open_refresh(row, writer.jkt)
                if rotated and plain["refresh_token"] == token.refresh_token:  # landed; its answer was lost
                    return _stored(row, token, plain, vault_engine.value_digest(row.access_sealed),
                                   int(token.expires_at.timestamp()))
                if plain["refresh_token"] != used:
                    return None
                reread = False
            lease.id = tokens.take_lease(row, writer, lease.id)["lease_id"]
            value, expires_at = _write_once(row, plain, token, rotated, writer, lease.id)
            return _stored(row, token, plain, vault_engine.value_digest(value), expires_at)
        except WireError as e:
            last = e.code
            if e.code in _STALE:
                reread = True
            elif e.code in ("lease_lost", "lease_held"):
                if not rotated:
                    return None
            else:
                raise
        except (server_key.Unavailable, DatabaseFailure, ZkError) as e:
            if not rotated:
                raise
            last = type(e).__name__.lower()
            # A database error may be a commit whose answer was lost: only the row can say.
            reread = reread or isinstance(e, DatabaseFailure)
        except Connection.DoesNotExist:
            raise services.NotConnected("This connection is no longer connected.") from None
    if rotated:
        services.record(services.Subject.of(row), "server_write_failed", warn=True, machine=NAME, rotated=True,
                        error=last,
                        summary=f"{row.owner_label}'s {tokens._title(row)} refresh token rotated on {NAME} and "
                                "could not be stored; it may have to be connected again")
        raise _connect_again(Refused, "canopy-web could not store this connection's new token, so it may stop "
                                      "working.")
    raise _refused(row, f"the write-back was refused: {last}")


def _no_longer_a_recipient(row: Connection, writer: tokens.Writer, lease: _Lease) -> None:
    """A rotated token is in hand, and the row, read again, is not sealed to canopy-web. With the
    switch still on that is a reconnect while the key was failing: a new grant owing nothing to this
    token, so nothing is lost (None). Otherwise the owner turned it off or shared without it, so it
    can't write: the row keeps the old refresh token, which may be dead. Say so, and mark it for a
    reconnect if the provider rotates, so the person isn't surprised later (`Refused`). A write nobody
    can finish needs no lease, and nothing to suspect when it would have expired."""
    if row.state == Connection.REVOKING:
        raise WireError(409, "revoking", "This connection is being disconnected.")  # `_refreshed` revokes the token
    if row.server_use:
        return None
    rotates = getattr(providers.CLASSES.get(row.provider), "rotates_refresh_token", False)
    with transaction.atomic():
        # Only the envelope just read: a reconnect since then replaced the token this is about.
        locked = Connection.objects.select_for_update(of=("self",)).filter(pk=row.pk,
                                                                           sealed_digest=row.sealed_digest).first()
        if locked is not None:
            if rotates:
                locked.refresh_failed_at = timezone.now()
            if locked.lease_id == lease.id:
                locked.lease_id, locked.lease_holder, locked.lease_expires_at = None, "", None
            locked.save(update_fields=["refresh_failed_at", "lease_id", "lease_holder", "lease_expires_at",
                                       "updated_at"])
    title = tokens._title(row)
    services.record(services.Subject.of(row), "server_write_failed", warn=True, machine=NAME, rotated=True,
                    error="not_a_recipient",
                    summary=f"{row.owner_label}'s {title} refresh token rotated on {NAME} just as its owner took "
                            "canopy-web off it, so canopy-web couldn't store the new one. What is stored may have "
                            "stopped working; if so, connect it again")
    raise _connect_again(Refused, f"Who can use this {title} connection changed while canopy-web was refreshing it, "
                                  "so canopy-web couldn't store the new sign-in.")


def _stored(row: Connection, token: providers.TokenResponse, plain: dict, digest: str,
            expires_at: int) -> Access:
    _remember(row.pk, digest, token.access_token, plain["instance_url"], expires_at)
    return Access(token.access_token, plain["instance_url"], digest)


# ---- revoking --------------------------------------------------------------------------------

def may_revoke(conn: Connection) -> bool:
    """Could canopy-web revoke `conn` itself: its key is configured and `conn` is sealed to it? While
    the key can't be read, a row with the switch on counts, since a KMS outage must not lose the
    revoke; the sweep tries again. Reads only the cached key: callers hold a row lock. A v3 row's
    key is the RSA recipient key."""
    if _is_v3(conn.sealed):
        if not server_key_rsa.available():
            return False
        kid, _ = rcpt.server_kids(cached_only=True)
        if not kid:
            return conn.server_use
        return ("device", kid) in zk_seal.sealed_targets(conn.sealed)
    if not server_key.available():
        return False
    jwk = server_key.cached_public_jwk()
    if jwk is None:
        return conn.server_use
    return ("device", device_keys.thumbprint(jwk)) in zk_seal.sealed_targets(conn.sealed)


def revoke_if_able(conn: Connection, *, stop_on_kms: bool = False) -> bool:
    """`try_revoke`, for a caller who only needs to know whether the row is gone."""
    return try_revoke(conn, stop_on_kms=stop_on_kms) is not None


def try_revoke(conn: Connection, *, stop_on_kms: bool = False) -> str | None:
    """Revoke `conn`, being disconnected, through canopy-web's own key, and delete it as a holder's
    confirmation does (`services.finish_revoking`). At the provider only when no other connection
    of that account through that app remains. `REVOKED`: it was ended at the provider and the row is
    gone. `GONE`: the row is gone without that. None leaves it `revoking`
    for its holders and the next sweep. A failure that can never pass (what it holds fails a check, the
    app has no client, the provider refused the client) with no machine able to revoke deletes it now,
    recorded `revoke_unconfirmed`, or the account couldn't connect again for days. Never raises, since
    a person's disconnect has already happened; `stop_on_kms`: `server_key.Unavailable` does, for
    the sweep, which then spares the rest of its tick."""
    try:
        return _revoke(conn)
    except server_key.Unavailable:
        _revoke_failed(conn, "kms_unavailable")
        if stop_on_kms:
            raise
        return None
    except Exception as e:  # noqa: BLE001 — a failure here must never reach the person disconnecting
        _revoke_failed(conn, type(e).__name__.lower())
        return None


def _revoke_rotated(row: Connection, p: providers.Provider, refresh_token: str) -> None:
    """The row was disconnected with a rotated refresh token in hand, which nobody else can ever
    revoke: the row's envelope holds the one before it. Best effort, and never raises, since the
    caller is on its way to saying the connection is gone. Keeps the rule that a revoke at the
    provider waits until no other connection of that account remains."""
    try:
        if services.other_live_connections(row).exists():
            return
        p.revoke(refresh_token)
    except providers.ProviderError as e:
        if isinstance(e, providers.ProviderUnavailable) or e.code not in _ALREADY_DEAD:
            _revoke_failed(row, services._error_code(e), during="server_revoke_rotated")
            return
    except Exception as e:  # noqa: BLE001
        _revoke_failed(row, type(e).__name__.lower(), during="server_revoke_rotated")
        return
    services.record(services.Subject.of(row), "server_revoked_rotated", machine=NAME)


def _revoke_failed(conn: Connection, error: str, *, during: str = "server_revoke") -> None:
    error = error if services._ERROR_CODE.fullmatch(error or "") else "unrecognised"
    try:
        services.record(services.Subject.of(conn), "revoke_failed", warn=True, during=during, machine=NAME,
                        error=error)
    except Exception as e:  # noqa: BLE001
        logger.warning("connections.revoke_failed connection=%s error=%s", conn.pk, type(e).__name__)


def _revoke(conn: Connection) -> str | None:
    _forget(conn.pk)
    row = Connection.objects.select_related("app__workspace", "agent__workspace", "user").filter(pk=conn.pk).first()
    if row is None:
        return GONE
    if row.state != Connection.REVOKING or not _key_available(row):
        return None
    me = _me(row)
    if ("device", me) not in zk_seal.sealed_targets(row.sealed):
        return None
    ended = not services.other_live_connections(row).exists()
    if ended:
        try:
            plain = _open_refresh(row, me)
            p = services._configured(row.app)
        except (services.NotConfigured, Refused) as e:
            return _revoke_never_works(row, e.code)
        try:
            p.revoke(plain["refresh_token"])
        except providers.ProviderUnavailable as e:
            _revoke_failed(row, services._error_code(e))
            return None
        except providers.ProviderError as e:
            if e.code not in _ALREADY_DEAD:
                return _revoke_never_works(row, services._error_code(e))
    services.finish_revoking(row, machine=NAME, revoked=True)
    return REVOKED if ended else GONE


def _revoke_never_works(row: Connection, error: str) -> str | None:
    """Trying again won't help. A machine that can revoke still may, so it is left to one; with none,
    delete now, as a disconnect does when nothing holds it. `GONE` when the row is gone."""
    _revoke_failed(row, error)
    if rcpt.revokers(row):
        return None
    subject = services.Subject.of(row)
    deleted, _ = Connection.objects.filter(pk=row.pk, state=Connection.REVOKING).delete()
    if deleted:
        services.record(subject, "revoke_unconfirmed", warn=True, reason="refused",
                        summary=f"{subject.owner}'s {subject.provider} ({subject.account_label}) deleted: canopy-web "
                                "could not revoke it and no machine holds it")
    return GONE
