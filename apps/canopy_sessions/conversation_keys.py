"""A sensitive conversation's key: canopy-web can WRITE the conversation and never read
it back.

**The key pair.** When a session becomes sensitive it gets a P-256 ECDH key pair
(`ensure_key`). The public half is `SessionKey.public_jwk`; the private half is wrapped
at once to the starter's vault key (`UserVaultKeyset.public_jwk`) and let go. canopy-web
saw it once because it made it — the same stance as `zk_seal` — and cannot open
anything sealed to it afterwards.

**Sealing** (`seal_words`): each stored message's words go into an ECIES envelope —
`apps/common/ecdh_es.py`, the vault's own `wrapEcdhEs` — with the conversation's public
key as recipient and `message_info` (`canopy-chat/v1/message|<conversation>|<turn_index>|<role>`)
as HKDF info and AES-GCM associated data:

    cc1: + b64u(JSON {"c": conversation, "i": turn_index, "r": role, "alg": "ecdh-es", "epk", "n", "ct"})

where `ct` opens to JSON `{"plaintext", "content"}`. `c`, `i` and `r` say what the envelope
was bound to when it was sealed (a fork carries the same envelope at a new index).

**Wraps**: `{"alg": "ecdh-es", "epk", "n", "ct"}` of the 32-byte private scalar, info
`canopy-chat/v1/wrap|<conversation>|<user id>`. One per person (`SessionKeyWrap`): the
starter's is made here; anyone added later gets one from a browser already in the
conversation, which unwraps its own and wraps it again (`add_wrap` checks the shape).

Byte compatibility with the browser (`frontend/src/vault/sealedChat.ts`) is pinned by
`docs/vault/chat-v1/chat_v1_vectors.json`, which `vectors()` produces and both
`tests/test_conversation_keys.py` and `sealedChat.test.ts` check.

**v2 (hybrid post-quantum), read only.** `docs/vault/chat-v2/chat_v2_reference.py`
defines `cc2:` envelopes and the hybrid wrap (`alg` "ecdh-es+mlkem1024", info
`canopy-chat/v2/wrap|…`) whose plaintext is the conversation key's scalar, or its scalar
and ML-KEM seed (96 bytes). Stored rows and wraps of either version are accepted here
(`is_envelope`, `_check_key_wrap`); this module still writes only v1.

**v3 (algorithm-agile, RSA-4096), read only.** `docs/vault/chat-v3/chat_v3_reference.py`
defines `cc3:` envelopes, which name their alg from the registry
(`apps/common/crypto_registry.py`), and the "rsa-oaep-4096" wrap of a conversation key to
a person whose vault key is RSA (its plaintext is a P-256 scalar or an RSA key's PKCS#8).
`cc3` rows are envelopes (`is_envelope`); a wrap is taken only when its alg is one the
person's key receives and `crypto_policy` allows for a person (the dormant hybrid is not,
by default).
"""
from __future__ import annotations

import json
import logging
import uuid

from cryptography.hazmat.primitives.asymmetric import ec
from django.db import IntegrityError, transaction

from apps.common import crypto_policy, crypto_registry, ecdh_es
from apps.passkeys.api_vault import prf_input
from apps.passkeys.models import UserVaultKeyset
from apps.workspaces import links

from .models import Message, Session, SessionKey, SessionKeyWrap

log = logging.getLogger(__name__)

PREFIX = "cc1:"
#: chat-v2 §3: a message sealed with the hybrid KEM. Read, never written here yet.
PREFIX_V2 = "cc2:"
#: chat-v3 §3: a message sealed with any registry alg. Read, never written here yet.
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


def key_of(session: Session) -> SessionKey | None:
    cached = getattr(session, "_conversation_key", None)
    if cached is not None:
        return cached
    key = SessionKey.objects.filter(session_id=session.pk).first()
    if key is not None:
        session._conversation_key = key
    return key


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
      Slack, by a host's grant — a new pair made here, wrapped to its starter
      (`created_by`, else `starter`, the person whose act made it sensitive) when they
      have a vault key; None when not."""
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
    scalar, public_jwk = ecdh_es.generate()
    try:
        with transaction.atomic():
            key = SessionKey.objects.create(session=session, conversation=session.pk, public_jwk=public_jwk)
            SessionKeyWrap.objects.create(
                session=session, user_id=person.pk, recipient_jkt=ecdh_es.jkt(keyset.public_jwk),
                wrap=ecdh_es.wrap(scalar, keyset.public_jwk, wrap_info(session.pk, person.pk)))
    except IntegrityError:
        # A concurrent writer made it first: theirs is the conversation's key.
        key = SessionKey.objects.filter(session_id=session.pk).first()
    finally:
        del scalar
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
    return key


def check_offer(user, offered) -> dict:
    """A conversation key pair made in `user`'s browser (`SessionCreateIn.conversation_key`):
    its public half, and its private half wrapped there to `user`'s CURRENT vault key.
    The server cannot open the wrap; it checks the public key is a P-256 point, the wrap
    is the shape and length of a wrapped scalar, and `recipient_jkt` names `user`'s
    vault key. Returns the cleaned offer, or raises WrapRefused."""
    keyset = _keyset(user)
    if keyset is None:
        raise WrapRefused("you have no vault key to hold a conversation key")
    if not isinstance(offered, dict):
        raise WrapRefused("a conversation key is {public_jwk, wrap, recipient_jkt}")
    jwk = offered.get("public_jwk")
    try:
        public = ecdh_es.jwk_of(ecdh_es.public_key(jwk if isinstance(jwk, dict) else {}))
    except (ValueError, TypeError):
        raise WrapRefused("public_jwk is not a P-256 public key") from None
    if offered.get("recipient_jkt") != ecdh_es.jkt(keyset.public_jwk):
        raise WrapRefused("that key is not wrapped to your current vault key; reload and try again")
    try:
        wrap = _check_key_wrap(offered.get("wrap"), recipient_jwk=keyset.public_jwk, conversation_jwk=public)
    except ecdh_es.ShapeError as exc:
        raise WrapRefused(f"not a conversation key wrap: {exc}") from None
    try:
        conversation = uuid.UUID(str(offered.get("conversation")))
    except ValueError:
        raise WrapRefused("conversation must be a UUID") from None
    return {"conversation": conversation, "public_jwk": public, "wrap": wrap,
            "recipient_jkt": offered["recipient_jkt"], "user_id": user.pk}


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
        key = SessionKey.objects.filter(session_id=session.pk).first()
    if key is not None:
        session._conversation_key = key
    return key


def copy_key(source: Session, target: Session) -> SessionKey | None:
    """`target` carries `source`'s conversation on (a fork): the same key pair, bound to
    the same conversation, and every wrap `source` has. Whatever key `target` was given
    on its own at birth is replaced."""
    key = key_of(source)
    if key is None:
        return None
    with transaction.atomic():
        SessionKeyWrap.objects.filter(session=target).delete()
        SessionKey.objects.filter(session=target).delete()
        copied = SessionKey.objects.create(session=target, conversation=key.conversation,
                                           public_jwk=key.public_jwk)
        SessionKeyWrap.objects.bulk_create([
            SessionKeyWrap(session=target, user_id=w.user_id, wrap=w.wrap,
                           recipient_jkt=w.recipient_jkt, created_by_id=w.created_by_id)
            for w in SessionKeyWrap.objects.filter(session=source)])
    target._conversation_key = copied
    return copied


def seal_words(session: Session, index: int, words: dict, role: str | None = None) -> str | None:
    """`words` sealed to the conversation's public key at `index`, or None when the
    conversation has no key (its starter has no vault key): then nothing of the words
    is kept, rather than kept where canopy-web could read them."""
    key = key_of(session)
    if key is None:
        log.warning("sensitive session %s has no conversation key; its words at %s are not kept",
                    session.pk, index)
        return None
    return envelope(key.conversation, key.public_jwk, index, words, role=role)


def envelope(conversation, public_jwk: dict, index: int, words: dict, *, role: str | None = None,
             **pinned) -> str:
    body = json.dumps(words, sort_keys=True, separators=(",", ":")).encode()
    sealed = ecdh_es.wrap(body, public_jwk, message_info(conversation, index, role), **pinned)
    out = {"c": str(conversation), "i": int(index), **({"r": role} if role else {}), **sealed}
    return PREFIX + ecdh_es.b64u(json.dumps(out, separators=(",", ":")).encode())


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
        alg = _PREFIX_ALG.get(sealed[:4])
        if alg is None:
            try:
                alg = str(json.loads(crypto_registry.unb64u(sealed[4:])).get("alg", "unknown"))
            except (ValueError, AttributeError, crypto_registry.ShapeError):
                alg = "unreadable"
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
    """What a reader's browser needs to open the conversation: its public key, the
    conversation it is bound to, and the reader's OWN wrap (None when they were never
    given one, or their vault key changed since — `current` says which). Asked only
    for a reader `sensitivity.reads_content` admitted. None for a conversation with
    no key."""
    key = key_of(session)
    if key is None:
        return None
    mine = None
    keyset = _keyset(user)
    if user is not None and getattr(user, "is_authenticated", False):
        mine = SessionKeyWrap.objects.filter(session=session, user_id=user.pk).first()
    current = bool(mine and keyset and mine.recipient_jkt == ecdh_es.jkt(keyset.public_jwk))
    return {
        "conversation": str(key.conversation),
        "public_jwk": key.public_jwk,
        "wrap": mine.wrap if mine else None,
        "recipient_jkt": mine.recipient_jkt if mine else "",
        "current": current,
        "keyset": _keyset_out(user, keyset) if keyset else None,
        "index_offsets": index_offsets(session),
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
    """A person's current vault public key, to wrap the conversation key to."""
    keyset = _keyset(user)
    if keyset is None:
        return None
    return {"user_id": user.pk, "public_jwk": keyset.public_jwk, "jkt": ecdh_es.jkt(keyset.public_jwk)}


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


def add_wrap(session: Session, user, wrap, *, recipient_jkt: str, by) -> SessionKeyWrap:
    """Store `wrap`, made in `by`'s browser, as `user`'s copy of the conversation key.
    The server cannot open it; it checks what it can: the shape, that it is the length
    of a wrapped P-256 scalar, and that it names `user`'s CURRENT vault key.

    It is written only where `user` holds no copy for that key (CopyExists otherwise):
    a copy for an OLDER vault key is provably stale (its `recipient_jkt` names a key
    they no longer have) and is replaced; a current one that does not open is set
    aside by its holder first (`set_aside_my_copy`)."""
    from apps.agents.credentials import login_test_key  # noqa: PLC0415 — agents imports this app
    from apps.harness import sensitivity  # noqa: PLC0415 — harness's gate reads this module lazily

    if key_of(session) is None:
        raise WrapRefused("this conversation has no key to share")
    # An agent login's test vault key receives a copy only of a conversation that
    # login is itself in — never one it was merely named to.
    if not login_test_key.is_person(user) and not sensitivity.is_conversation_person(session, user=user):
        raise WrapRefused(f"{getattr(user, 'email', 'that login')} is an agent's login and is not in "
                          "this conversation; its test vault key holds only its own conversations")
    keyset = _keyset(user)
    if keyset is None:
        raise WrapRefused(f"{getattr(user, 'email', 'they')} has no vault key yet, so they cannot "
                          "read a sensitive conversation; ask them to set one up first")
    current = ecdh_es.jkt(keyset.public_jwk)
    if recipient_jkt != current:
        raise WrapRefused("that wrap is not for their current vault key; reload and try again")
    try:
        clean = _check_key_wrap(wrap, recipient_jwk=keyset.public_jwk, conversation_jwk=key_of(session).public_jwk)
    except ecdh_es.ShapeError as exc:
        raise WrapRefused(f"not a conversation key wrap: {exc}") from None
    with transaction.atomic():
        held = SessionKeyWrap.objects.select_for_update().filter(session=session, user=user).first()
        if held is not None and held.recipient_jkt == current:
            raise CopyExists(user)
        row, _ = SessionKeyWrap.objects.update_or_create(
            session=session, user=user,
            defaults={"wrap": clean, "recipient_jkt": recipient_jkt, "created_by": by})
    return row


def set_aside_my_copy(session: Session, user) -> bool:
    """`user`'s own act: their copy of this conversation's key does not open for them
    (broken, or wrapped to a key they lost), so they drop it and someone in it can give
    them a fresh one (`add_wrap`). Only the holder can; True if they held one."""
    return SessionKeyWrap.objects.filter(session=session, user_id=user.pk).delete()[0] > 0


def has_current_wrap(session: Session, user) -> bool:
    keyset = _keyset(user)
    return bool(keyset) and SessionKeyWrap.objects.filter(
        session=session, user_id=user.pk, recipient_jkt=ecdh_es.jkt(keyset.public_jwk)).exists()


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
    """Which of `user_ids` hold no copy of the key for their CURRENT vault key: someone
    added before it became sensitive, or whose vault key changed since. One read for
    the people list (`ParticipantOut.needs_key`). Empty for a conversation with no key."""
    if key_of(session) is None:
        return set()
    ids = set(user_ids)
    current = {k.user_id: ecdh_es.jkt(k.public_jwk)
               for k in UserVaultKeyset.objects.filter(user_id__in=ids)}
    held = {w.user_id: w.recipient_jkt for w in SessionKeyWrap.objects.filter(session=session, user_id__in=ids)}
    return {uid for uid in ids if uid not in current or held.get(uid) != current[uid]}


def my_copies(user) -> list[dict]:
    """Every conversation key `user` holds a copy of, for their browser to re-wrap
    before they replace their vault key (`PUT /my-keys` after). What is said is never
    here: a wrap, the conversation's public key, and enough to name it to its owner
    (the agent, when it started)."""
    rows = (SessionKeyWrap.objects.filter(user_id=user.pk)
            .select_related("session", "session__agent"))
    out = []
    for w in rows:
        key = SessionKey.objects.filter(session_id=w.session_id).first()
        if key is None:
            continue
        agent = w.session.agent
        out.append({
            "session_id": str(w.session_id), "conversation": str(key.conversation),
            "public_jwk": key.public_jwk, "wrap": w.wrap, "recipient_jkt": w.recipient_jkt,
            "agent_name": (agent.name if agent is not None else "") or "",
            "workspace": w.session.workspace_id or "",
            "started_at": w.session.created_at,
        })
    return out


def replace_my_copies(user, copies: list[dict]) -> int:
    """Store `copies` — `{session_id, wrap, recipient_jkt}`, each re-wrapped in the
    person's browser to their NEW vault key — over the copies they already hold. Only
    a copy they hold is replaced (this never puts them in a conversation), and only to
    their current vault key. Returns how many were stored; raises WrapRefused on the
    first bad one, storing none."""
    keyset = _keyset(user)
    if keyset is None:
        raise WrapRefused("you have no vault key")
    want = ecdh_es.jkt(keyset.public_jwk)
    clean = []
    for i, c in enumerate(copies):
        if c.get("recipient_jkt") != want:
            raise WrapRefused(f"copies[{i}] is not for your current vault key")
        try:
            clean.append((str(c.get("session_id")), _check_key_wrap(c.get("wrap"), recipient_jwk=keyset.public_jwk)))
        except ecdh_es.ShapeError as exc:
            raise WrapRefused(f"copies[{i}]: not a conversation key wrap: {exc}") from None
    n = 0
    with transaction.atomic():
        for session_id, wrap in clean:
            n += SessionKeyWrap.objects.filter(session_id=session_id, user_id=user.pk).update(
                wrap=wrap, recipient_jkt=want, created_by=user)
    return n


def drop_wrap(session: Session, user_id) -> None:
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
