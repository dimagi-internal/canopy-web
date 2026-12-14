"""Rotating a sensitive conversation's key: a new RSA-4096 key, the history re-sealed to it
in pages, the old key deleted — all made in browsers, since canopy-web holds no key that
opens the conversation (`conversation_keys`).

Why: a conversation's key otherwise never changes, so a person who left still holds a copy
that opens everything sealed before they left, and a P-256 key stays P-256 (the crypto
policy's end state allows RSA-4096 only; docs/design/crypto-agility.md § Rotation, per key
type). Design: docs/design/pq-hybrid-vault-wraps.md § Conversation-key rotation, with
RSA-4096 in place of the hybrid.

1. **Start** (`rotate`). A person in the conversation who holds a copy of its current key,
   from their browser, makes a new RSA-4096 key pair, wraps its private half (PKCS#8) to
   every person who holds a copy of the current key and is still in the conversation
   (and may wrap it to anyone else in it), and posts the public half with the wraps. The
   server checks each wrap as it checks any copy (`conversation_keys.checked_wrap_to`),
   refuses (409) when someone who must get one is left out, and stores the new
   `SessionKey.version` (n + 1, the same `conversation`) with its wraps in one
   transaction. From then on every new row is sealed to it (`seal_words` reads the newest
   key; a browser seals files to `sealed_key`, which is the newest). Posting the same
   public key again returns the version it made; another one while a rotation is
   unfinished is refused (409): finish that one first.
2. **Re-seal** (`page`, `reseal_messages`, `reseal_attachment`). A browser holding both
   keys walks the rows still sealed to an older version, a page at a time: it opens each
   and seals it again as `cc3` (a file as `cf3` / `cfb3`) to the new key. The server never
   opens either; it checks the new envelope's HEADER against the old one's — `cc3`, the
   alg the new key receives, the new key's `kid`, the conversation, and the old
   envelope's `i` and `r` (a file: its `c`, `a`, `u`) — and swaps the row only if it still
   holds the old value (compare-and-swap), so two browsers, or a run cut short and
   resumed, never lose or double a row. A row is "under the new key" exactly when it is
   `cc3` / `cf3` "rsa-oaep-4096" naming the newest key's kid; everything else is old.
3. **Finish** (`finish_if_done`). Once no row and no sent file is under an older version,
   the older versions and every wrap of them are deleted (in the call that re-sealed the
   last one, and again on every state read, idempotently). A file uploaded but never sent
   whose sealed copy is under an older key is deleted with it: it was never part of the
   conversation, and its uploader attaches it again.

An interrupted rotation is resumed by the next browser of someone in it who holds copies
of both keys (`GET …/conversation-key/rotation` says what is left). Someone added while it
is unfinished is given the newest version only, and reads the rows still under an older
one once the re-seal is done.

What a rotation cannot do: take back what a departed person already read or copied, or
reach rows already in a database backup (they age out under its retention).
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Count

from apps.common import crypto_registry

from . import attachment_storage, conversation_keys, private_attachments
from .models import Attachment, Message, Session, SessionKey, SessionKeyWrap

log = logging.getLogger(__name__)

RSA = crypto_registry.RSA_OAEP_4096
#: The most rows one state read hands out, and one re-seal call takes.
PAGE = 50
#: How much bigger a re-sealed message's ciphertext may be than the old one's: the same
#: words, serialized again by a browser (which escapes less than Python does).
_GROWTH = 6


class RotationRefused(ValueError):
    """A rotation or re-seal canopy-web will not store. `status` is the HTTP status."""

    def __init__(self, message: str, status: int = 409, missing: list | None = None):
        super().__init__(message)
        self.status = status
        self.missing = missing or []


# ── who must hold the new key ──────────────────────────────────────────────────────


def must_receive(session: Session, *, campaign: bool = True) -> list[int]:
    """The people a rotation must wrap the new key to: everyone holding a copy of the
    current version who is still in the conversation (`sensitivity.is_conversation_person`).
    A person who left kept nothing of the new key, which is the point.

    While a rotation campaign REQUIRES this conversation's rotation, the people with no key
    of an allowed algorithm are left out (`rotation_campaigns.conversation_plan`): they are
    dropped, never given a disallowed copy. `campaign=False`: everyone, as the campaign
    itself asks."""
    from apps.harness import sensitivity  # noqa: PLC0415 — harness's gate reads this app lazily

    key = conversation_keys.key_of(session, fresh=True)
    if key is None:
        return []
    holders = (SessionKeyWrap.objects.filter(session=session, version=key.version)
               .select_related("user").order_by("user_id"))
    out = [w.user_id for w in holders if sensitivity.is_conversation_person(session, user=w.user)]
    if campaign:
        _, droppable = _campaign_plan(session)
        out = [uid for uid in out if uid not in droppable]
    return out


def _campaign_plan(session: Session):
    """`(item, droppable user ids)` of a rotation campaign due on this conversation."""
    from apps.agents.credentials import rotation_campaigns  # noqa: PLC0415 — agents imports this app

    return rotation_campaigns.conversation_plan(session)


def recipients(session: Session) -> list[dict]:
    """What a rotating browser wraps the new key to: each person `must_receive` names, as
    `conversation_keys.recipient` describes them (P-256 key, RSA key and binding, algs)."""
    from apps.agents.credentials import login_test_key  # noqa: PLC0415 — agents imports this app

    users = get_user_model().objects.filter(pk__in=must_receive(session)).order_by("pk")
    out = []
    for user in users:
        found = conversation_keys.recipient(user)
        if found is not None:
            out.append({**found, "email": user.email, "test_key": not login_test_key.is_person(user)})
    return out


# ── 1. start ───────────────────────────────────────────────────────────────────────


def pending(session: Session) -> bool:
    """A rotation is unfinished: the conversation still holds more than one key version."""
    return SessionKey.objects.filter(session_id=session.pk).count() > 1


def rotate(session: Session, by, public_jwk, wraps: list[dict]) -> SessionKey:
    """Store a new key version made in `by`'s browser: `public_jwk` (RSA-4096, allowed by
    policy for a conversation) and `wraps` [{user_id, wrap, recipient_jkt}], one per person.
    Returns the new (or, repeated, the same) version. RotationRefused otherwise."""
    from apps.harness import sensitivity  # noqa: PLC0415 — harness's gate reads this app lazily

    current = conversation_keys.key_of(session, fresh=True)
    if current is None:
        raise RotationRefused("this conversation has no key to rotate")
    if not conversation_keys.has_current_wrap(session, by):
        raise RotationRefused("only someone holding a copy of this conversation's current key can rotate it", 403)
    try:
        public = conversation_keys.checked_conversation_jwk(public_jwk, rsa_only=True)
    except conversation_keys.WrapRefused as exc:
        raise RotationRefused(str(exc), 422) from None
    if crypto_registry.kid(current.public_jwk) == crypto_registry.kid(public):
        return current  # this very rotation, posted again
    if pending(session):
        raise RotationRefused("this conversation's key is already being rotated: finish that rotation "
                              "(re-seal what is left) before starting another")
    users = {u.pk: u for u in get_user_model().objects.filter(
        pk__in=[w.get("user_id") for w in wraps if isinstance(w.get("user_id"), int)])}
    clean, seen = [], set()
    for i, item in enumerate(wraps):
        user = users.get(item.get("user_id"))
        if user is None or not sensitivity.is_conversation_person(session, user=user):
            raise RotationRefused(f"wraps[{i}]: nobody with that id is in this conversation", 422)
        if user.pk in seen:
            raise RotationRefused(f"wraps[{i}]: a second copy for the same person", 422)
        seen.add(user.pk)
        try:
            _, wrap = conversation_keys.checked_wrap_to(session, user, item.get("wrap"),
                                                        recipient_jkt=item.get("recipient_jkt") or "",
                                                        conversation_jwk=public)
        except conversation_keys.WrapRefused as exc:
            raise RotationRefused(f"wraps[{i}]: {exc}", 422) from None
        clean.append((user.pk, wrap, item["recipient_jkt"]))
    item, droppable = _campaign_plan(session)
    if item is not None:
        # A campaign's rotation writes only what its target policy allows a person: no downgrade.
        algs = item.campaign.target_policy.get("kem", {}).get("person") or []
        bad = [i for i, (_, wrap, _) in enumerate(clean) if wrap.get("alg") not in algs]
        if bad:
            raise RotationRefused(f"wraps[{bad[0]}]: the rotation campaign '{item.campaign.reason}' makes "
                                  f"{', '.join(algs)} copies only", 422)
    missing = [uid for uid in must_receive(session) if uid not in seen]
    if missing:
        emails = list(get_user_model().objects.filter(pk__in=missing).order_by("pk").values_list("email", flat=True))
        raise RotationRefused("the new key must be wrapped to everyone in this conversation who holds its "
                              f"current key; missing: {', '.join(emails)}", missing=missing)
    try:
        with transaction.atomic():
            key = SessionKey.objects.create(session=session, version=current.version + 1,
                                            conversation=current.conversation, public_jwk=public)
            SessionKeyWrap.objects.bulk_create([
                SessionKeyWrap(session=session, user_id=uid, version=key.version, wrap=wrap,
                               recipient_jkt=jkt, created_by=by)
                for uid, wrap, jkt in clean])
    except IntegrityError:
        # Someone else's rotation landed first: theirs stands, this one is refused below.
        newest = conversation_keys.key_of(session, fresh=True)
        if newest is not None and crypto_registry.kid(newest.public_jwk) == crypto_registry.kid(public):
            return newest
        raise RotationRefused("another rotation of this conversation's key started first; reload") from None
    session._conversation_key = key
    log.info("session %s: conversation key rotated to version %s", session.pk, key.version)
    if item is not None:
        dropped = [row for uid, row in sorted(droppable.items()) if uid not in seen]
        _campaign_rotated(session, key.version, dropped, f"browser:{getattr(by, 'email', '')}")
    return key


def _campaign_rotated(session: Session, version: int, dropped: list, by: str) -> None:
    from apps.agents.credentials import rotation_campaigns  # noqa: PLC0415 — agents imports this app

    rotation_campaigns.conversation_rotated(session, version=version, dropped=dropped, by=by)


# ── 2. re-seal ─────────────────────────────────────────────────────────────────────


def _under(newest_kid: str, body: dict | None) -> bool:
    """Is a row whose clear header is `body` sealed to the newest key (kid `newest_kid`)?"""
    return bool(body) and body.get("alg") == RSA and body.get("kid") == newest_kid


def _old_messages(session: Session, newest_kid: str):
    for m in (Message.objects.filter(session_id=session.pk, sealed__isnull=False)
              .only("id", "turn_index", "role", "sealed").order_by("turn_index", "id").iterator()):
        if conversation_keys.is_envelope(m.sealed) and not _under(newest_kid, conversation_keys.header(m.sealed)):
            yield m


def _old_attachments(session: Session, newest_kid: str, *, sent: bool = True):
    rows = (Attachment.objects.filter(session_id=session.pk, sensitive=True, sent_at__isnull=not sent)
            .exclude(sealed_name__isnull=True).exclude(sealed_blob_key="").order_by("created_at"))
    for a in rows:
        if not _under(newest_kid, private_attachments.name_header(a.sealed_name)):
            yield a


def page(session: Session, *, limit: int = PAGE) -> dict:
    """Where the conversation's rotation stands — finishing it first when nothing is left
    (`finish_if_done`) — and the next page of rows still under an older key. For a reader
    `sensitivity.reads_content` admitted: it carries sealed rows."""
    finish_if_done(session)
    keys = conversation_keys.keys_of(session)
    if not keys:
        return {"version": 0, "versions": [], "pending": False, "messages_left": 0, "attachments_left": 0,
                "messages": [], "attachments": []}
    newest = keys[-1]
    kid = crypto_registry.kid(newest.public_jwk)
    messages, attachments, m_left, a_left = [], [], 0, 0
    if len(keys) > 1:
        for m in _old_messages(session, kid):
            m_left += 1
            if len(messages) < limit:
                messages.append({"id": m.pk, "turn_index": m.turn_index, "role": m.role, "sealed": m.sealed})
        for a in _old_attachments(session, kid):
            a_left += 1
            if len(attachments) < limit:
                attachments.append({"id": a.pk, "uploaded_by": a.uploaded_by_id, "sealed_name": a.sealed_name,
                                    "blob_url": f"/api/canopy-sessions/attachments/{a.pk}/sealed"})
    return {
        "version": newest.version,
        "versions": [{"version": k.version, "alg": crypto_registry.kem_for_key(k.public_jwk),
                      "kid": crypto_registry.kid(k.public_jwk), "created_at": k.created_at} for k in keys],
        "pending": len(keys) > 1,
        "messages_left": m_left,
        "attachments_left": a_left,
        "messages": messages,
        "attachments": attachments,
    }


def _checked_message(old: str, new, key: SessionKey, kid: str) -> str:
    """`new`, when it is the cc3 re-seal of the stored envelope `old` to `key`: never opened,
    its header checked against the old one's. RotationRefused otherwise."""
    if not isinstance(new, str) or not new.startswith(conversation_keys.PREFIX_V3):
        raise RotationRefused("a re-sealed message is cc3", 422)
    before, after = conversation_keys.header(old), conversation_keys.header(new)
    if before is None or after is None:
        raise RotationRefused("not a sealed message", 422)
    try:
        env = crypto_registry.check_envelope({k: v for k, v in after.items() if k not in ("c", "i", "r")},
                                             what="sealed", algs={RSA})
    except crypto_registry.ShapeError as exc:
        raise RotationRefused(str(exc), 422) from None
    if env["kid"] != kid:
        raise RotationRefused("a re-sealed message is sealed to the conversation's newest key", 422)
    if after.get("c") != str(key.conversation):
        raise RotationRefused("a re-sealed message belongs to this conversation", 422)
    if after.get("i") != before.get("i") or after.get("r") != before.get("r"):
        raise RotationRefused("a re-sealed message keeps the place and speaker it was sealed at", 422)
    if len(crypto_registry.unb64u(env["ct"])) > _GROWTH * len(crypto_registry.unb64u(before.get("ct", ""))) + 1024:
        raise RotationRefused("a re-sealed message holds the same words", 422)
    return new


def reseal_messages(session: Session, items: list[dict]) -> dict:
    """Swap each `{id, sealed}` in for the row's envelope sealed to an older key, after
    `_checked_message`. A row that already moved on (re-sealed by someone else, or a new
    value) is left alone and counted in `skipped`. Finishes the rotation if this emptied it."""
    newest = conversation_keys.key_of(session, fresh=True)
    if newest is None or not pending(session):
        raise RotationRefused("this conversation's key is not being rotated")
    if len(items) > PAGE:
        raise RotationRefused(f"at most {PAGE} messages at a time", 422)
    kid = crypto_registry.kid(newest.public_jwk)
    ids = [i.get("id") for i in items]
    rows = {m.pk: m.sealed for m in Message.objects.filter(session_id=session.pk, pk__in=ids).only("id", "sealed")}
    planned = []
    for n, item in enumerate(items):
        old = rows.get(item.get("id"))
        if not conversation_keys.is_envelope(old):
            raise RotationRefused(f"messages[{n}]: no sealed message with that id in this conversation", 422)
        if _under(kid, conversation_keys.header(old)):
            planned.append((item["id"], None, None))
            continue
        try:
            planned.append((item["id"], old, _checked_message(old, item.get("sealed"), newest, kid)))
        except RotationRefused as exc:
            raise RotationRefused(f"messages[{n}]: {exc}", exc.status) from None
    done = skipped = 0
    with transaction.atomic():
        for pk, old, new in planned:
            if new is None:
                skipped += 1
                continue
            won = Message.objects.filter(pk=pk, session_id=session.pk, sealed=old).update(sealed=new)
            done += won
            skipped += 1 - won
    finished = finish_if_done(session)
    return {"resealed": done, "skipped": skipped, "finished": finished}


def reseal_attachment(session: Session, attachment_id, sealed_name, blob: bytes) -> dict:
    """Swap a sent file's people's copy — `sealed_name` (`cf3:`) and `blob` (`cfb3`) sealed in
    a browser to the newest key, bound to the same conversation, attachment and uploader —
    in for its copy under an older key. The new blob is stored under a new object key, the
    row swapped only if it still names the old copy, and the old object deleted on commit."""
    newest = conversation_keys.key_of(session, fresh=True)
    if newest is None or not pending(session):
        raise RotationRefused("this conversation's key is not being rotated")
    kid = crypto_registry.kid(newest.public_jwk)
    attachment = (Attachment.objects.filter(session_id=session.pk, sensitive=True, sent_at__isnull=False,
                                            pk=attachment_id)
                  .exclude(sealed_name__isnull=True).exclude(sealed_blob_key="").first())
    if attachment is None:
        raise RotationRefused("no sealed file with that id in this conversation", 404)
    if _under(kid, private_attachments.name_header(attachment.sealed_name)):
        return {"resealed": 0, "skipped": 1, "finished": finish_if_done(session)}
    if not (isinstance(sealed_name, str) and sealed_name.startswith(private_attachments.NAME_PREFIX_V3)
            and bytes(blob[:4]) == private_attachments.BLOB_MAGIC_V3):
        raise RotationRefused("a re-sealed file is cf3 / cfb3", 422)
    try:
        private_attachments.check_sealed_name(sealed_name, attachment, newest.conversation, key_jwk=newest.public_jwk)
        private_attachments.check_sealed_blob(
            blob, attachment, newest.conversation, key_jwk=newest.public_jwk,
            max_bytes=private_attachments.max_blob_bytes(settings.ATTACHMENT_MAX_UPLOAD_BYTES))
    except private_attachments.SealedRefused as exc:
        raise RotationRefused(str(exc), 422) from None
    old_name, old_key = attachment.sealed_name, attachment.sealed_blob_key
    new_key = f"{private_attachments.blob_key(session.pk, attachment.pk)}-v{newest.version}"
    attachment_storage.put(new_key, blob, "application/octet-stream")
    with transaction.atomic():
        won = Attachment.objects.filter(pk=attachment.pk, sealed_name=old_name, sealed_blob_key=old_key) \
            .update(sealed_name=sealed_name, sealed_blob_key=new_key)
        # The object no row names any more: the old one when this won, this one when it lost.
        gone = [old_key] if won else [new_key]
        transaction.on_commit(lambda: private_attachments.delete_objects(gone))
    return {"resealed": won, "skipped": 1 - won, "finished": finish_if_done(session)}


# ── 3. finish ──────────────────────────────────────────────────────────────────────


def finish_if_done(session: Session) -> bool:
    """Delete the older key versions and their wraps once nothing stored is sealed to them
    (and every unsent file still under one). True when the conversation holds one version
    after this; idempotent."""
    keys = conversation_keys.keys_of(session)
    if len(keys) <= 1:
        return True
    kid = crypto_registry.kid(keys[-1].public_jwk)
    if next(_old_messages(session, kid), None) is not None or next(_old_attachments(session, kid), None) is not None:
        return False
    with transaction.atomic():
        # Their objects go on commit, with the rows (`signals._private_attachment_objects_go_with_it`).
        unsent = [a.pk for a in _old_attachments(session, kid, sent=False)]
        if unsent:
            Attachment.objects.filter(pk__in=unsent).delete()
        older = [k.version for k in keys[:-1]]
        SessionKeyWrap.objects.filter(session_id=session.pk, version__in=older).delete()
        SessionKey.objects.filter(session_id=session.pk, version__in=older).delete()
    session._conversation_key = keys[-1]
    log.info("session %s: conversation key rotation finished at version %s", session.pk, keys[-1].version)
    _campaign_finished(session)
    return True


def _campaign_finished(session: Session) -> None:
    from apps.agents.credentials import rotation_campaigns  # noqa: PLC0415 — agents imports this app

    rotation_campaigns.conversation_finished(session)


def coverage() -> dict:
    """For the crypto coverage report: conversations whose rotation is unfinished."""
    unfinished = (SessionKey.objects.values("session_id").annotate(n=Count("id")).filter(n__gt=1).count())
    return {"rotations_in_progress": unfinished}

