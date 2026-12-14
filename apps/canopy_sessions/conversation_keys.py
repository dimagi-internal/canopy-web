"""A sensitive conversation's key: canopy-web can WRITE the conversation and never read
it back.

**The key pair.** When a session becomes sensitive it gets a key pair (`ensure_key`): an
RSA-4096 one when `crypto_policy` prefers "rsa-oaep-4096" for a conversation (the default),
else P-256. The public half is `SessionKey.public_jwk`; the private half (an RSA key's
PKCS#8, or a P-256 scalar) is wrapped at once to the starter's vault key and let go.
canopy-web saw it once because it made it — the same stance as `zk_seal` — and cannot open
anything sealed to it afterwards. A key the starter's BROWSER made (`check_offer`) is
preferred: canopy-web never sees its private half.

**Sealing** (`seal_words`): each stored message's words go into one registry envelope
(`apps/common/crypto_registry.py`) sealed to the conversation's public key, bound to the
conversation, the row's index and its speaker. The format follows the KEY:

    RSA key  (chat-v3 §3)  cc3: + b64u(JSON {"c", "i", "r", "alg": "rsa-oaep-4096", "kid", "wk", "n", "ct"}),
                           info = aad = v3_info("canopy-chat/v1/message|<c>|<i>|<r>", alg)
    P-256 key (chat-v1)    cc1: + b64u(JSON {"c", "i", "r", "alg": "ecdh-es", "epk", "n", "ct"}),
                           info = aad = "canopy-chat/v1/message|<c>|<i>|<r>"

A conversation keyed P-256 before RSA writers keeps writing `cc1` until its key is rotated
(`key_rotation`): the format follows the key, so one conversation never mixes two formats
under one key. `ct` opens to JSON `{"plaintext", "content"}`. `c`, `i` and `r` say what the
envelope was bound to when it was sealed (a fork carries the same envelope at a new index).

**Wraps** (`SessionKeyWrap`, one per person and key version): the private half in an
envelope whose alg follows the PERSON's key — "rsa-oaep-4096" to their RSA-4096 key
(bound by their P-256 key, `UserVaultKeyset.rsa_binding`; info `v3_info(wrap_info, alg)`,
chat-v3 §2), else chat-v1's "ecdh-es" to their P-256 key (info `wrap_info`). The starter's
is made here or in their browser; anyone added later gets one from a browser already in
the conversation, which unwraps its own and wraps it again (`add_wrap` checks the shape,
the person's key, and the downgrade guard).

**Versions.** A conversation's key can be rotated (`key_rotation`): a new RSA key is a
new `SessionKey.version`, every new row is sealed to it at once, and the rows sealed to
an older one are re-sealed by a browser in the conversation; the old version and its
wraps are deleted when none is left. `key_of` is the newest; `reader_key` also hands a
reader their copies of the older ones while a rotation is unfinished.

Byte compatibility with the browser (`frontend/src/vault/sealedChat.ts`) is pinned by
`docs/vault/chat-v1/chat_v1_vectors.json` (`vectors()`) and
`docs/vault/chat-v3/chat_v3_vectors.json` (the reference's), which both
`tests/test_conversation_keys.py` / `tests/test_crypto_agility.py` and the browser's tests
check.

**v2 (hybrid post-quantum), read only.** `docs/vault/chat-v2/chat_v2_reference.py`
defines `cc2:` envelopes and the hybrid wrap (`alg` "ecdh-es+mlkem1024", info
`canopy-chat/v2/wrap|…`) whose plaintext is the conversation key's scalar, or its scalar
and ML-KEM seed (96 bytes). Stored rows and wraps are accepted here (`is_envelope`,
`_check_key_wrap`); a write is refused by policy (the hybrid is dormant).
"""
from __future__ import annotations

import json
import logging
import uuid

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from django.conf import settings
from django.db import IntegrityError, transaction

from apps.common import crypto_policy, crypto_registry, ecdh_es
from apps.passkeys.api_vault import prf_input
from apps.passkeys.models import UserVaultKeyset
from apps.workspaces import links

from .models import Message, Session, SessionKey, SessionKeyWrap

log = logging.getLogger(__name__)

RSA, EC = crypto_registry.RSA_OAEP_4096, crypto_registry.ECDH_ES
#: chat-v1 §3: a message sealed to a P-256 conversation key.
PREFIX = "cc1:"
#: chat-v2 §3: a message sealed with the hybrid KEM. Read, never written (dormant).
PREFIX_V2 = "cc2:"
#: chat-v3 §3: a message sealed with any registry alg; written for an RSA conversation key.
PREFIX_V3 = "cc3:"
#: What a wrapped conversation key may be: its P-256 scalar, (chat-v2 §1, only in a
#: hybrid wrap) its scalar and its 64-byte ML-KEM seed, or (chat-v3 §1) an RSA-4096 key's
#: PKCS#8 DER, about 2.4 KB.
_SCALAR_LEN, _HYBRID_KEY_LEN = 32, 96
_RSA_KEY_LENS = range(2300, 2501)
#: What the person is told when they cannot hold one: a contact (no canopy account) or
#: a canopy user with no vault key.
NEEDS_VAULT_KEY = ("a sensitive conversation needs a canopy account with a vault key; "
                   "set yours up at {url}")


class CannotHold(ValueError):
    """This principal cannot start or hold a sensitive conversation. A ValueError, so a
    send path already turns it into a 422 carrying the sentence."""

    def __init__(self):
        super().__init__(NEEDS_VAULT_KEY.format(url=links.public_url("/settings#vault-key")))


def message_info(conversation, index: int, role: str | None = None) -> str:
    """The HKDF info and AES-GCM associated data of one message's envelope. Since the
    role is bound too (`r` in the envelope), a stored row cannot be served as another
    speaker's; an envelope without `r` binds conversation and index only."""
    base = f"canopy-chat/v1/message|{conversation}|{index}"
    return f"{base}|{role}" if role else base


def wrap_info(conversation, user_id) -> str:
    return f"canopy-chat/v1/wrap|{conversation}|{user_id}"


def _keyset(user):
    """`user`'s vault key, as a conversation's key may be wrapped to it: a person's, or
    an agent login's TEST vault key while its agent has the switch on
    (`login_test_key.may_hold_vault_key`). Any other login's key is not one."""
    from apps.agents.credentials import login_test_key  # noqa: PLC0415 — agents imports this app

    if user is None or not getattr(user, "is_authenticated", False):
        return None
    keyset = UserVaultKeyset.objects.filter(user_id=user.pk).first()
    if keyset is None or not login_test_key.may_hold_vault_key(user):
        return None
    return keyset


def can_hold(*, user=None, contact=None) -> bool:
    """Whether this principal may start or hold a sensitive conversation: a canopy
    user with a vault key. A contact cannot, for now."""
    return contact is None and _keyset(user) is not None


def check_holder(*, user=None, contact=None) -> None:
    if not can_hold(user=user, contact=contact):
        raise CannotHold()


def key_of(session: Session, *, fresh: bool = False) -> SessionKey | None:
    """The conversation's CURRENT key: its newest version. `fresh` skips the copy cached on
    `session`, for a writer that must seal to the newest even if a rotation landed since."""
    cached = None if fresh else getattr(session, "_conversation_key", None)
    if cached is not None:
        return cached
    key = SessionKey.objects.filter(session_id=session.pk).order_by("-version").first()
    if key is not None:
        session._conversation_key = key
    return key


def keys_of(session: Session) -> list[SessionKey]:
    """Every version the conversation still holds, oldest first: more than one only while a
    rotation is unfinished (`key_rotation`)."""
    return list(SessionKey.objects.filter(session_id=session.pk).order_by("version"))


def kid_of(key: SessionKey) -> str:
    """The key's RFC 7638 thumbprint: what a cc3 / cf3 / cfb3 envelope to an RSA key names."""
    return crypto_registry.kid(key.public_jwk)


def conversation_kem_algs() -> list[str]:
    """What the policy lets a conversation key be, preferred first (the browser makes the first)."""
    return list(crypto_policy.policy()["kem"][crypto_policy.CONVERSATION])


def person_kem_algs() -> list[str]:
    """What the policy lets a person's copy of a conversation key be wrapped with, preferred first."""
    return list(crypto_policy.policy()["kem"][crypto_policy.PERSON])


def rsa_of(keyset) -> dict:
    """A person's RSA-4096 key and its binding by their P-256 key (checked when it was
    registered, `zk.checked_rsa`), as a browser verifies it before wrapping to it; {} when
    they have none."""
    if keyset is None or not keyset.rsa_kid:
        return {}
    return {"rsa_public_jwk": keyset.rsa_public_jwk, "rsa_kid": keyset.rsa_kid,
            "rsa_binding": keyset.rsa_binding}


def _new_key_pair() -> tuple[bytes, dict]:
    """A conversation key pair, of the kind the policy prefers for a conversation: an
    RSA-4096 key's PKCS#8 DER and public JWK, or a P-256 scalar and public JWK. Its private
    half is wrapped at once and let go (`ensure_key`)."""
    if crypto_policy.preferred("kem", crypto_policy.CONVERSATION) != RSA:
        return ecdh_es.generate()
    priv = rsa.generate_private_key(public_exponent=crypto_registry.RSA_E, key_size=crypto_registry.RSA_BITS)
    der = priv.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())
    return der, rsa_jwk(priv.public_key())


def rsa_jwk(pub) -> dict:
    """The public JWK of an RSA key, as chat-v3 and zk-v3 write it ({kty, n, e})."""
    numbers = pub.public_numbers()
    return {"kty": "RSA", "n": crypto_registry.b64u(numbers.n.to_bytes(crypto_registry.RSA_BYTES, "big")),
            "e": crypto_registry.b64u(numbers.e.to_bytes(3, "big"))}


def wrap_for(keyset, private_half: bytes, conversation, user_id) -> dict:
    """The conversation key's private half wrapped to a person, by canopy-web: to their RSA
    key when they have one and the policy allows RSA for a person, else to their P-256 key
    (a policy that allows no RSA for them is the one case that falls back)."""
    v1 = wrap_info(conversation, user_id)
    rsa_jwk_ = rsa_of(keyset).get("rsa_public_jwk")
    if rsa_jwk_ and crypto_policy.allowed("kem", RSA, crypto_policy.PERSON):
        info = crypto_registry.bare_info(RSA, v1)
        return crypto_registry.seal_envelope(RSA, private_half, rsa_jwk_, info=info, aad=info.encode())
    return ecdh_es.wrap(private_half, keyset.public_jwk, v1)


def ensure_key(session: Session, *, starter=None, offered: dict | None = None) -> SessionKey | None:
    """The conversation's key, made now if it has none. Idempotent; never raises for a
    missing vault key (the send path refuses, `require_key`).

    * already keyed → that key;
    * it carries on a conversation that has one (`parent_session`: a fork, a successor,
      a branch) and its creator is one of that conversation's people (`_carries_on`)
      → the same key pair and the same people's wraps (`copy_key`). Naming a private
      chat as `parent` is not a way to its key: someone not in it gets a key of their
      own;
    * a key pair its starter's BROWSER made (`offered`, checked by `check_offer`) →
      that one: canopy-web never sees its private half;
    * otherwise — no browser was there: a conversation made sensitive mid-turn, from
      Slack, by a host's grant — a new pair made here (RSA-4096 under the default policy:
      a second or so of CPU, once per conversation), wrapped to its starter (`created_by`,
      else `starter`, the person whose act made it sensitive) when they have a vault key;
      None when not."""
    key = key_of(session)
    if key is not None:
        return key
    parent = Session.objects.filter(pk=session.parent_session_id).first() if session.parent_session_id else None
    if parent is not None and key_of(parent) is not None and _carries_on(session, parent, starter):
        return copy_key(parent, session)
    if offered is not None:
        return _store_offer(session, offered)
    person = session.created_by if session.created_by_id else starter
    keyset = _keyset(person)
    if keyset is None:
        return None
    private_half, public_jwk = _new_key_pair()
    try:
        with transaction.atomic():
            key = SessionKey.objects.create(session=session, conversation=session.pk, public_jwk=public_jwk)
            SessionKeyWrap.objects.create(
                session=session, user_id=person.pk, recipient_jkt=ecdh_es.jkt(keyset.public_jwk),
                wrap=wrap_for(keyset, private_half, session.pk, person.pk))
    except IntegrityError:
        # A concurrent writer made it first: theirs is the conversation's key.
        key = key_of(session, fresh=True)
    finally:
        del private_half
    if key is not None:
        session._conversation_key = key
    return key


def _carries_on(session: Session, parent: Session, starter=None) -> bool:
    """Whether `session` may carry `parent`'s key on: its creator (else `starter`) is
    one of `parent`'s own people (`sensitivity.is_conversation_person`) — its creator
    or a participant — never an agent admin or co-tenant who can merely see it."""
    from apps.harness import sensitivity  # noqa: PLC0415 — harness's gate reads this module lazily

    person = session.created_by if session.created_by_id else starter
    return person is not None and sensitivity.is_conversation_person(parent, user=person)


def require_key(session: Session, *, user=None, contact=None) -> SessionKey:
    """The key a send into a sensitive conversation seals under — made for its
    creator if it has none yet — or CannotHold: a contact never holds one, nobody
    can write words nobody could read back, and a sender who did not start it never
    becomes its key's holder by sending (a conversation nobody started — an agent's
    own thread — stays keyless, and takes no words)."""
    if contact is not None:
        raise CannotHold()
    key = ensure_key(session)
    if key is None:
        raise CannotHold()
    _refuse_while_rotation_required(session)
    return key


class RotationRequired(CannotHold):
    """A rotation campaign requires this conversation's key to be rotated before anything
    new is sealed to it (`rotation_campaigns.conversation_rotation_required`): the first of
    its people to open it in a browser rotates it, and then words are taken again."""

    def __init__(self, reason: str):
        ValueError.__init__(self, f"This conversation's key must be changed first (rotation campaign: {reason}). "
                                  "Open it in canopy-web and it is changed for you; then send again.")


def _refuse_while_rotation_required(session: Session) -> None:
    from apps.agents.credentials import rotation_campaigns  # noqa: PLC0415 — agents imports this app

    item = rotation_campaigns.conversation_rotation_required(session)
    if item is not None:
        raise RotationRequired(item.campaign.reason)


def check_offer(user, offered) -> dict:
    """A conversation key pair made in `user`'s browser (`SessionCreateIn.conversation_key`):
    its public half, and its private half wrapped there to `user`'s CURRENT vault key.
    The server cannot open the wrap; it checks the public key is a P-256 point or an
    RSA-4096 key (e = 65537) of a kind the policy allows a conversation key to be, the wrap
    is the shape and length of that key's private half wrapped to `user`'s P-256 key or
    (rsa-oaep-4096, naming its kid) RSA key, and `recipient_jkt` names `user`'s vault key.
    Returns the cleaned offer, or raises WrapRefused."""
    keyset = _keyset(user)
    if keyset is None:
        raise WrapRefused("you have no vault key to hold a conversation key")
    if not isinstance(offered, dict):
        raise WrapRefused("a conversation key is {public_jwk, wrap, recipient_jkt}")
    public = checked_conversation_jwk(offered.get("public_jwk"))
    if offered.get("recipient_jkt") != ecdh_es.jkt(keyset.public_jwk):
        raise WrapRefused("that key is not wrapped to your current vault key; reload and try again")
    try:
        wrap = check_person_wrap(offered.get("wrap"), keyset, conversation_jwk=public)
    except ecdh_es.ShapeError as exc:
        raise WrapRefused(f"not a conversation key wrap: {exc}") from None
    try:
        conversation = uuid.UUID(str(offered.get("conversation")))
    except ValueError:
        raise WrapRefused("conversation must be a UUID") from None
    return {"conversation": conversation, "public_jwk": public, "wrap": wrap,
            "recipient_jkt": offered["recipient_jkt"], "user_id": user.pk}


def checked_conversation_jwk(jwk, *, rsa_only: bool = False) -> dict:
    """A conversation key's public half, cleaned: a P-256 point ({kty, crv, x, y}) or an
    RSA-4096 key with e = 65537 ({kty, n, e}), of a kind the policy allows a conversation
    key to receive (`crypto_policy.require`, CONVERSATION). WrapRefused otherwise."""
    try:
        kty = crypto_registry.key_type(jwk)
    except (crypto_registry.ShapeError, TypeError, AttributeError):
        raise WrapRefused("public_jwk is not a P-256 or RSA-4096 public key") from None
    if rsa_only and kty != "RSA":
        raise WrapRefused("a rotated conversation key is RSA-4096")
    public = ({"kty": "RSA", "n": jwk["n"], "e": jwk["e"]} if kty == "RSA"
              else ecdh_es.jwk_of(ecdh_es.public_key(jwk)))
    try:
        crypto_policy.require("kem", crypto_registry.kem_for_key(public), crypto_policy.CONVERSATION,
                              "conversation key")
    except crypto_policy.AlgRefused as exc:
        raise WrapRefused(str(exc)) from None
    return public


def _store_offer(session: Session, offer: dict) -> SessionKey | None:
    """Keep a browser-made key pair (`check_offer`) as the conversation's key. Kept even
    for a conversation not sensitive yet: if it becomes so later, its words are sealed to
    this key, not to one canopy-web made."""
    if offer.get("user_id") != session.created_by_id:
        log.warning("session %s: a conversation key offered by someone other than its starter", session.pk)
        return None
    try:
        with transaction.atomic():
            key = SessionKey.objects.create(session=session, conversation=offer["conversation"],
                                            public_jwk=offer["public_jwk"])
            SessionKeyWrap.objects.create(session=session, user_id=session.created_by_id,
                                          recipient_jkt=offer["recipient_jkt"], wrap=offer["wrap"])
    except IntegrityError:
        key = key_of(session, fresh=True)
    if key is not None:
        session._conversation_key = key
    return key


def copy_key(source: Session, target: Session) -> SessionKey | None:
    """`target` carries `source`'s conversation on (a fork): the same key pair — every
    version, while a rotation is unfinished — bound to the same conversation, and every
    wrap `source` has. Whatever key `target` was given on its own at birth is replaced."""
    keys = keys_of(source)
    if not keys:
        return None
    with transaction.atomic():
        SessionKeyWrap.objects.filter(session=target).delete()
        SessionKey.objects.filter(session=target).delete()
        copied = SessionKey.objects.bulk_create([
            SessionKey(session=target, version=k.version, conversation=k.conversation, public_jwk=k.public_jwk)
            for k in keys])
        SessionKeyWrap.objects.bulk_create([
            SessionKeyWrap(session=target, user_id=w.user_id, version=w.version, wrap=w.wrap,
                           recipient_jkt=w.recipient_jkt, created_by_id=w.created_by_id)
            for w in SessionKeyWrap.objects.filter(session=source)])
    target._conversation_key = copied[-1]
    return copied[-1]


def seal_words(session: Session, index: int, words: dict, role: str | None = None) -> str | None:
    """`words` sealed to the conversation's CURRENT public key at `index` (read fresh, so a
    rotation that landed since this session was loaded is honoured), or None when the
    conversation has no key (its starter has no vault key): then nothing of the words
    is kept, rather than kept where canopy-web could read them."""
    key = key_of(session, fresh=True)
    if key is None:
        log.warning("sensitive session %s has no conversation key; its words at %s are not kept",
                    session.pk, index)
        return None
    return envelope(key.conversation, key.public_jwk, index, words, role=role)


def envelope(conversation, public_jwk: dict, index: int, words: dict, *, role: str | None = None,
             **pinned) -> str:
    """One message's words sealed to the conversation key `public_jwk`: `cc3` (chat-v3 §3)
    to an RSA key, `cc1` (chat-v1) to a P-256 one — the format follows the key."""
    body = json.dumps(words, sort_keys=True, separators=(",", ":")).encode()
    v1 = message_info(conversation, index, role)
    bound = {"c": str(conversation), "i": int(index), **({"r": role} if role else {})}
    if crypto_registry.declared_kty(public_jwk) == "RSA":
        info = crypto_registry.v3_info(v1, RSA)
        sealed = crypto_registry.seal_envelope(RSA, body, public_jwk, info=info, aad=info.encode(), **pinned)
        return PREFIX_V3 + ecdh_es.b64u(json.dumps({**bound, **sealed}, separators=(",", ":")).encode())
    sealed = ecdh_es.wrap(body, public_jwk, v1, **pinned)
    return PREFIX + ecdh_es.b64u(json.dumps({**bound, **sealed}, separators=(",", ":")).encode())


def header(sealed) -> dict | None:
    """The clear header of a stored `cc1:` / `cc2:` / `cc3:` envelope — `c`, `i`, `r` and the
    envelope's own fields (`alg`, `kid` …) — without opening it; None for anything else. A
    `cc1` / `cc2` header's `alg` is the one its prefix fixes."""
    if not is_envelope(sealed):
        return None
    try:
        body = json.loads(crypto_registry.unb64u(sealed[4:]))
    except (ValueError, crypto_registry.ShapeError):
        return None
    if not isinstance(body, dict):
        return None
    fixed = _PREFIX_ALG.get(sealed[:4])
    if fixed is not None:
        body["alg"] = fixed
    return body


def is_envelope(value) -> bool:
    return isinstance(value, str) and value.startswith((PREFIX, PREFIX_V2, PREFIX_V3))


#: The alg a message's prefix fixes, for the formats whose envelope names only one.
_PREFIX_ALG = {PREFIX: crypto_registry.ECDH_ES, PREFIX_V2: crypto_registry.ECDH_ES_MLKEM1024}


def message_algs() -> dict[str, int]:
    """How many stored messages are sealed with each alg (`apps/system/crypto_coverage.py`):
    from each envelope's prefix, and for a `cc3` row its header's `alg`. Never opened —
    canopy-web holds no key that could."""
    counts: dict[str, int] = {}
    for sealed in Message.objects.filter(sealed__startswith="cc").values_list("sealed", flat=True).iterator():
        body = header(sealed)
        alg = str(body.get("alg", "unknown")) if body is not None else "unreadable"
        counts[alg] = counts.get(alg, 0) + 1
    return counts


def _key_lens(alg, conversation_jwk) -> tuple[int, ...]:
    """The lengths a wrapped conversation key may have: by the conversation key's type
    when known (every key stored today is P-256), else any a conversation key can be."""
    kty = crypto_registry.declared_kty(conversation_jwk) if conversation_jwk is not None else None
    ec_lens = (_SCALAR_LEN, _HYBRID_KEY_LEN) if alg == crypto_registry.ECDH_ES_MLKEM1024 else (_SCALAR_LEN,)
    if kty == "EC":
        return ec_lens
    if kty == "RSA":
        return tuple(_RSA_KEY_LENS)
    return ec_lens + tuple(_RSA_KEY_LENS)


def _check_key_wrap(wrap, *, recipient_jwk: dict | None = None, conversation_jwk: dict | None = None,
                    policy: bool = True) -> dict:
    """A wrapped conversation key (a registry envelope, `crypto_registry.check_envelope`):
    the length of the key it holds (`_key_lens`); with `recipient_jwk`, an alg that person's
    key receives; with `policy` (every write), an alg `crypto_policy` allows for a person.
    Raises ecdh_es.ShapeError."""
    alg = wrap.get("alg") if isinstance(wrap, dict) else None
    clean = crypto_registry.check_envelope(wrap, plaintext_len=_key_lens(alg, conversation_jwk))
    if recipient_jwk is not None and not crypto_registry.key_takes(clean["alg"], recipient_jwk):
        raise ecdh_es.ShapeError(f"an {clean['alg']} wrap cannot be made to that person's vault key")
    if policy:
        try:
            crypto_policy.require("kem", clean["alg"], crypto_policy.PERSON, "wrap")
        except crypto_policy.AlgRefused as exc:
            raise ecdh_es.ShapeError(str(exc)) from None
    return clean


def downgrade_refused() -> bool:
    """Is the downgrade guard on (`CRYPTO_REFUSE_DOWNGRADE`, the vault's own switch,
    `vault_engine.downgrade_refused`)? Browsers never downgrade (`writers.kemFor`), guard or
    not; the switch exists for the canopy CLI, which writes only P-256 until it writes RSA."""
    return bool(getattr(settings, "CRYPTO_REFUSE_DOWNGRADE", False))


def check_person_wrap(wrap, keyset, *, conversation_jwk: dict | None = None, policy: bool = True) -> dict:
    """A copy of a conversation key wrapped to the person whose vault keyset is `keyset`:
    an "rsa-oaep-4096" wrap is checked against their RSA key (it must name its kid,
    `UserVaultKeyset.rsa_kid`); any other alg against their P-256 key — and, once they hold
    an RSA key, refused as a downgrade while the guard is on. Raises ecdh_es.ShapeError."""
    alg = wrap.get("alg") if isinstance(wrap, dict) else None
    if alg == RSA:
        if not keyset.rsa_kid:
            raise ecdh_es.ShapeError("an rsa-oaep-4096 wrap needs the person's RSA key, and they have none")
        clean = _check_key_wrap(wrap, recipient_jwk=keyset.rsa_public_jwk, conversation_jwk=conversation_jwk,
                                policy=policy)
        if clean["kid"] != keyset.rsa_kid:
            raise ecdh_es.ShapeError("that rsa-oaep-4096 wrap is not to the person's current RSA key")
        return clean
    if keyset.rsa_kid and downgrade_refused():
        raise ecdh_es.ShapeError(f"this person has an RSA-4096 key; a new {alg} copy to them is refused "
                                 "(crypto_downgrade_refused)")
    return _check_key_wrap(wrap, recipient_jwk=keyset.public_jwk, conversation_jwk=conversation_jwk, policy=policy)


def seal_existing(session: Session) -> int:
    """Every row `session` stored IN CLEAR before it became sensitive, as a sensitive
    conversation stores it (`sensitivity.seal`): metadata columns, the words sealed to
    the conversation's public key — which canopy-web holds, so it can seal what it
    can no longer read back — and a tool's result dropped. With no key (its starter
    has no vault key) the words are not kept at all. Run by
    `services.add_runner_requirements` in the transaction that made it sensitive, so
    no reader ever sees the conversation sensitive with its old rows open. Returns
    how many rows it changed."""
    from apps.harness import sensitivity  # noqa: PLC0415 — harness's gate reads this module lazily

    changed = []
    for m in Message.objects.filter(session_id=session.pk, sealed__isnull=True).iterator():
        content = m.content if isinstance(m.content, dict) else {}
        if content.get("redacted") == sensitivity.REDACTED or content.get("withheld"):
            continue  # already metadata
        m.plaintext, new_content, m.sealed = sensitivity.seal(
            session, m.turn_index, m.role, m.plaintext, content)
        if content.get("client_id"):
            new_content["client_id"] = content["client_id"]
        m.content = new_content
        changed.append(m)
    if changed:
        Message.objects.bulk_update(changed, ["plaintext", "content", "sealed"], batch_size=500)
    return len(changed)


# ── who holds it ────────────────────────────────────────────────────────────


def reader_key(session: Session, user) -> dict | None:
    """What a reader's browser needs to open the conversation: its CURRENT public key
    (`version`), the conversation it is bound to, and the reader's OWN wrap of it (None when
    they were never given one, or their vault key changed since — `current` says which).
    While a rotation is unfinished (`key_rotation`), `previous` holds each older version
    still kept — its public key and the reader's wrap of it, if any — so the browser opens
    a row sealed to an older key (and re-seals it). Asked only for a reader
    `sensitivity.reads_content` admitted. None for a conversation with no key."""
    keys = keys_of(session)
    if not keys:
        return None
    key = keys[-1]
    session._conversation_key = key
    keyset = _keyset(user)
    mine: dict[int, SessionKeyWrap] = {}
    if user is not None and getattr(user, "is_authenticated", False):
        mine = {w.version: w for w in SessionKeyWrap.objects.filter(session=session, user_id=user.pk)}
    jkt = ecdh_es.jkt(keyset.public_jwk) if keyset else None
    held = mine.get(key.version)
    return {
        "conversation": str(key.conversation),
        "version": key.version,
        "public_jwk": key.public_jwk,
        "wrap": held.wrap if held else None,
        "recipient_jkt": held.recipient_jkt if held else "",
        "current": bool(held and jkt and held.recipient_jkt == jkt),
        "keyset": _keyset_out(user, keyset) if keyset else None,
        "index_offsets": index_offsets(session),
        "kem_algs": conversation_kem_algs(),
        "previous": [{"version": k.version, "public_jwk": k.public_jwk,
                      "wrap": mine[k.version].wrap if k.version in mine else None,
                      "recipient_jkt": mine[k.version].recipient_jkt if k.version in mine else ""}
                     for k in keys[:-1]],
    }


def index_offsets(session: Session) -> list[int] | None:
    """How far rows here may sit below the index their envelopes were sealed at. A fork
    renumbers the rows it copies (`placement.fork_at`) while each envelope keeps its own
    `i`, so a reader accepts `i == turn_index + d` for d in [0, *these]. [] for a
    conversation that is not a fork; None for a fork made before forks recorded it (the
    browser then checks only the conversation an envelope names)."""
    fork = (session.metadata or {}).get("fork")
    if not isinstance(fork, dict):
        return []
    value = fork.get("index_offsets")
    if not isinstance(value, list) or not all(isinstance(v, int) for v in value):
        return None
    return value


def keyset_for_browser(user) -> dict | None:
    """`user`'s own keyset (public half and seals), for their browser to open it with."""
    keyset = _keyset(user)
    return _keyset_out(user, keyset) if keyset else None


def _keyset_out(user, keyset) -> dict:
    """The reader's own vault keyset (public half and its seals), so a surface that
    has no browser session — the embedded panel — can unlock it in the browser."""
    return {"user_id": str(user.pk), "prf_input": prf_input(user.pk), "exists": True,
            "public_jwk": keyset.public_jwk, "seals": list(keyset.seals or [])}


def recipient(user) -> dict | None:
    """A person's current vault public key, to wrap the conversation key to: their P-256
    key (its thumbprint names the keyset), their RSA-4096 key and its binding by the P-256
    key when they have one, and the algs the policy lets a copy to a person be wrapped
    with (`kem_algs`, preferred first): a browser wraps RSA once the binding verifies
    (`writers.kemFor`). `conversation_kem_algs`: what a NEW conversation key may be."""
    keyset = _keyset(user)
    if keyset is None:
        return None
    return {"user_id": user.pk, "public_jwk": keyset.public_jwk, "jkt": ecdh_es.jkt(keyset.public_jwk),
            **rsa_of(keyset), "kem_algs": person_kem_algs(), "conversation_kem_algs": conversation_kem_algs()}


class WrapRefused(ValueError):
    pass


class CopyExists(WrapRefused):
    """They already hold a copy for their current vault key. Nobody else may write over
    it: the server cannot tell a good wrap from random bytes, so an overwrite could
    lock its holder out — the owner included — with nothing showing it."""

    def __init__(self, user=None):
        super().__init__(f"{getattr(user, 'email', None) or 'they'} already hold a copy of this "
                         "conversation's key for their current vault key; if it no longer opens, "
                         "they set it aside themselves (People → my copy does not open) and "
                         "then someone in it gives them a fresh one")


def checked_wrap_to(session: Session, user, wrap, *, recipient_jkt: str, conversation_jwk: dict):
    """(keyset, cleaned wrap): `wrap`, made in a browser, as `user`'s copy of the conversation
    key `conversation_jwk` — checked for what canopy-web can check (`check_person_wrap`: the
    shape, the length of that key's private half, the person's P-256 or RSA key, the
    downgrade guard), and that it names `user`'s CURRENT vault key. WrapRefused otherwise."""
    from apps.agents.credentials import login_test_key  # noqa: PLC0415 — agents imports this app
    from apps.harness import sensitivity  # noqa: PLC0415 — harness's gate reads this module lazily

    # An agent login's test vault key receives a copy only of a conversation that
    # login is itself in — never one it was merely named to.
    if not login_test_key.is_person(user) and not sensitivity.is_conversation_person(session, user=user):
        raise WrapRefused(f"{getattr(user, 'email', 'that login')} is an agent's login and is not in "
                          "this conversation; its test vault key holds only its own conversations")
    keyset = _keyset(user)
    if keyset is None:
        raise WrapRefused(f"{getattr(user, 'email', 'they')} has no vault key yet, so they cannot "
                          "read a sensitive conversation; ask them to set one up first")
    if recipient_jkt != ecdh_es.jkt(keyset.public_jwk):
        raise WrapRefused("that wrap is not for their current vault key; reload and try again")
    try:
        return keyset, check_person_wrap(wrap, keyset, conversation_jwk=conversation_jwk)
    except ecdh_es.ShapeError as exc:
        raise WrapRefused(f"not a conversation key wrap: {exc}") from None


def add_wrap(session: Session, user, wrap, *, recipient_jkt: str, by) -> SessionKeyWrap:
    """Store `wrap`, made in `by`'s browser, as `user`'s copy of the conversation's CURRENT
    key (`checked_wrap_to`). Someone added while a rotation is unfinished gets the current
    version only: they read the rows still sealed to an older one once the re-seal is done.

    It is written only where `user` holds no copy for that key (CopyExists otherwise):
    a copy for an OLDER vault key is provably stale (its `recipient_jkt` names a key
    they no longer have) and is replaced; a current one that does not open is set
    aside by its holder first (`set_aside_my_copy`)."""
    key = key_of(session, fresh=True)
    if key is None:
        raise WrapRefused("this conversation has no key to share")
    keyset, clean = checked_wrap_to(session, user, wrap, recipient_jkt=recipient_jkt,
                                    conversation_jwk=key.public_jwk)
    current = ecdh_es.jkt(keyset.public_jwk)
    with transaction.atomic():
        held = (SessionKeyWrap.objects.select_for_update()
                .filter(session=session, user=user, version=key.version).first())
        if held is not None and held.recipient_jkt == current:
            raise CopyExists(user)
        row, _ = SessionKeyWrap.objects.update_or_create(
            session=session, user=user, version=key.version,
            defaults={"wrap": clean, "recipient_jkt": recipient_jkt, "created_by": by})
    return row


def set_aside_my_copy(session: Session, user) -> bool:
    """`user`'s own act: their copy of this conversation's key does not open for them
    (broken, or wrapped to a key they lost), so they drop it — every version they hold —
    and someone in it can give them a fresh one (`add_wrap`). Only the holder can; True if
    they held one."""
    return SessionKeyWrap.objects.filter(session=session, user_id=user.pk).delete()[0] > 0


def has_current_wrap(session: Session, user) -> bool:
    """Whether `user` holds a copy of the CURRENT key version for their current vault key."""
    keyset = _keyset(user)
    key = key_of(session, fresh=True)
    return bool(keyset) and key is not None and SessionKeyWrap.objects.filter(
        session=session, user_id=user.pk, version=key.version,
        recipient_jkt=ecdh_es.jkt(keyset.public_jwk)).exists()


def holds_copy(session: Session, user) -> bool:
    """Whether `user` was given a copy of the conversation's key (current or not). The
    live socket carries a sensitive conversation's words, so it admits only someone who
    holds one (`sensitivity.hears_live`): a participant added before the conversation
    became sensitive has none until someone in it wraps them one. True for a
    conversation with no key: nothing is sealed, so there is nothing to hold."""
    if key_of(session) is None:
        return True
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    return SessionKeyWrap.objects.filter(session=session, user_id=user.pk).exists()


def without_current_copy(session: Session, user_ids) -> set:
    """Which of `user_ids` hold no copy of the CURRENT key for their CURRENT vault key:
    someone added before it became sensitive, or whose vault key changed since. One read for
    the people list (`ParticipantOut.needs_key`). Empty for a conversation with no key."""
    key = key_of(session, fresh=True)
    if key is None:
        return set()
    ids = set(user_ids)
    current = {k.user_id: ecdh_es.jkt(k.public_jwk)
               for k in UserVaultKeyset.objects.filter(user_id__in=ids)}
    held = {w.user_id: w.recipient_jkt for w in SessionKeyWrap.objects.filter(
        session=session, user_id__in=ids, version=key.version)}
    return {uid for uid in ids if uid not in current or held.get(uid) != current[uid]}


def my_copies(user) -> list[dict]:
    """Every conversation key `user` holds a copy of — one entry per key version while a
    rotation is unfinished — for their browser to re-wrap before they replace their vault
    key (`PUT /my-keys` after). What is said is never here: a wrap, the conversation's
    public key, and enough to name it to its owner (the agent, when it started)."""
    rows = list(SessionKeyWrap.objects.filter(user_id=user.pk).select_related("session", "session__agent"))
    keys = {(k.session_id, k.version): k
            for k in SessionKey.objects.filter(session_id__in={w.session_id for w in rows})}
    out = []
    for w in rows:
        key = keys.get((w.session_id, w.version))
        if key is None:
            continue
        agent = w.session.agent
        out.append({
            "session_id": str(w.session_id), "conversation": str(key.conversation), "version": w.version,
            "public_jwk": key.public_jwk, "wrap": w.wrap, "recipient_jkt": w.recipient_jkt,
            "agent_name": (agent.name if agent is not None else "") or "",
            "workspace": w.session.workspace_id or "",
            "started_at": w.session.created_at,
        })
    return out


def replace_my_copies(user, copies: list[dict]) -> int:
    """Store `copies` — `{session_id, version, wrap, recipient_jkt}`, each re-wrapped in the
    person's browser to their NEW vault key (its RSA key when it has one) — over the copies
    they already hold. Only a copy they hold is replaced (this never puts them in a
    conversation), and only to their current vault key. Returns how many were stored;
    raises WrapRefused on the first bad one, storing none."""
    keyset = _keyset(user)
    if keyset is None:
        raise WrapRefused("you have no vault key")
    want = ecdh_es.jkt(keyset.public_jwk)
    clean = []
    for i, c in enumerate(copies):
        if c.get("recipient_jkt") != want:
            raise WrapRefused(f"copies[{i}] is not for your current vault key")
        try:
            clean.append((str(c.get("session_id")), int(c.get("version") or 1),
                          check_person_wrap(c.get("wrap"), keyset)))
        except ecdh_es.ShapeError as exc:
            raise WrapRefused(f"copies[{i}]: not a conversation key wrap: {exc}") from None
    n = 0
    with transaction.atomic():
        for session_id, version, wrap in clean:
            n += SessionKeyWrap.objects.filter(session_id=session_id, user_id=user.pk, version=version).update(
                wrap=wrap, recipient_jkt=want, created_by=user)
    return n


def drop_wrap(session: Session, user_id) -> None:
    """A person leaves: every copy they hold, of every version, goes. (The key itself is
    not rotated by this: a member may rotate it, `key_rotation.rotate`.)"""
    SessionKeyWrap.objects.filter(session=session, user_id=user_id).delete()


# ── the cross-language vector ───────────────────────────────────────────────


def vectors() -> dict:
    """`docs/vault/chat-v1/chat_v1_vectors.json`: fixed keys and randomness through the
    server's own wrap and seal, for the browser to open byte for byte."""
    def priv(hex32):
        return ec.derive_private_key(int(hex32, 16), ec.SECP256R1())

    conversation, user_id, index = "0b7c1d2e-3f40-4a5b-8c6d-7e8f90a1b2c3", "7", 12
    conv, person = priv("5a" * 32), priv("3c" * 32)
    e_wrap, e_msg = priv("2e" * 32), priv("4d" * 32)
    nonce_wrap, nonce_msg = bytes.fromhex("000102030405060708090a0b"), bytes.fromhex("0c0d0e0f1011121314151617")
    scalar = conv.private_numbers().private_value.to_bytes(32, "big")
    person_jwk, conv_jwk = ecdh_es.jwk_of(person.public_key()), ecdh_es.jwk_of(conv.public_key())
    words = {"plaintext": "The patient's name is Ada.", "content": {"text": "The patient's name is Ada."}}
    return {
        "format": "canopy-chat/v1",
        "inputs": {
            "conversation": conversation, "user_id": user_id, "turn_index": index,
            "conversation_priv_scalar_hex": "5a" * 32, "conversation_pub_jwk": conv_jwk,
            "user_priv_scalar_hex": "3c" * 32, "user_pub_jwk": person_jwk,
            "ephemeral_wrap_scalar_hex": "2e" * 32, "ephemeral_message_scalar_hex": "4d" * 32,
            "nonce_wrap_hex": nonce_wrap.hex(), "nonce_message_hex": nonce_msg.hex(),
            "words": words,
        },
        "outputs": {
            "wrap_info": wrap_info(conversation, user_id),
            "message_info": message_info(conversation, index),
            "user_jkt": ecdh_es.jkt(person_jwk),
            "wrap": ecdh_es.wrap(scalar, person_jwk, wrap_info(conversation, user_id),
                                 _ephemeral=e_wrap, _nonce=nonce_wrap),
            "sealed": envelope(conversation, conv_jwk, index, words, _ephemeral=e_msg, _nonce=nonce_msg),
            "message_info_with_role": message_info(conversation, index, "assistant"),
            "sealed_with_role": envelope(conversation, conv_jwk, index, words, role="assistant",
                                         _ephemeral=e_msg, _nonce=nonce_msg),
        },
    }
