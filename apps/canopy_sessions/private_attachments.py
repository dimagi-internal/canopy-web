"""Files in a SENSITIVE conversation: the agent's copy for one turn, the people's sealed.

A private conversation's words reach the agent as its turn's prompt, in clear, in
transit: canopy-web holds the prompt only until the turn ends. A file is treated the
same way, not as an archive:

* **The agent's copy is transient.** The person's browser uploads the file for one
  turn (`api.upload_attachment`). canopy-web stores it, under a key that names no file
  (`plain_key`), only until the turn that claimed it (`send.claim_pending_attachments`
  → `bind_turn`) fetches it — the runner's download route serves it ONCE, to the box
  holding that turn, and deletes it as it does (`take_for_runner`) — or ends
  (`turn_close.close_turn` → `forget_turn`), whichever comes first. One never sent, or
  whose turn never ran, goes on the sensitive deadline (`sweep`). Forgetting deletes
  the object and blanks the row's `filename`, `storage_key` and exact type.
* **The people's copy is sealed in their browser** to the conversation's public key,
  bound to the conversation, the attachment and its uploader
  (`frontend/src/vault/sealedFiles.ts`): the name, type and size in `sealed_name`, the
  bytes as a blob at `sealed_blob_key`. The format follows the conversation's KEY: to an
  RSA-4096 key `cf3:` / `cfb3` (docs/vault/chat-v3/chat_v3_reference.py §4, §5:
  "rsa-oaep-4096", chat-v3 info strings), to a P-256 key `cf1:` / `cfb1` (ECDH-ES +
  HKDF-SHA256 + AES-256-GCM, chat-v1). canopy-web checks the envelopes' SHAPE
  (`check_sealed_name`, `check_sealed_blob`: the alg the conversation key receives, its
  kid for RSA) and cannot open either. A send claims only a file whose people's copy is
  stored, so nothing reaches the agent that its people cannot open again. A key rotation
  re-seals both copies to the new key (`key_rotation.reseal_attachment`).
* **No name anywhere else.** The turn's `origin_ref` names the file by id alone; the
  durable row keeps a size bucket (`size_bucket`) and a type family (`family`); no log
  line names a file. The runner learns the name from the one download.

docs/architecture/tenancy-sensitive-conversations.md § Sensitive conversations ("Files").

The hybrid post-quantum forms `cf2:` / `cfb2` (docs/vault/chat-v2/chat_v2_reference.py
§4, §5: `alg` "ecdh-es+mlkem1024", a 1568-byte `kct` beside `epk`) are accepted by the
same checks' shape, and refused at a write by `crypto_policy` (the hybrid is dormant).
Every version's alg must be one `crypto_policy` allows for a conversation key.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import struct

from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from ninja.errors import HttpError

from apps.common import crypto_policy, crypto_registry
from apps.harness.models import Turn

from . import attachment_storage
from .models import Attachment, Message

logger = logging.getLogger(__name__)

NAME_PREFIX = "cf1:"
BLOB_MAGIC = b"cfb1"
#: chat-v2: the same, sealed with the hybrid KEM.
NAME_PREFIX_V2 = "cf2:"
BLOB_MAGIC_V2 = b"cfb2"
#: chat-v3: the same, sealed with any registry alg.
NAME_PREFIX_V3 = "cf3:"
BLOB_MAGIC_V3 = b"cfb3"
_ALG_V1, _ALG_HYBRID = crypto_registry.ECDH_ES, crypto_registry.ECDH_ES_MLKEM1024
#: The algs each version's envelopes may name (v3: any in the registry).
_VERSION_ALGS = {1: {_ALG_V1}, 2: {_ALG_HYBRID}, 3: set(crypto_registry.KEMS)}
_NAME_PREFIXES = {NAME_PREFIX: 1, NAME_PREFIX_V2: 2, NAME_PREFIX_V3: 3}
_BLOB_MAGICS = {BLOB_MAGIC: 1, BLOB_MAGIC_V2: 2, BLOB_MAGIC_V3: 3}
#: The most a sealed name may be: a 255-character name and its type, sealed. A v2 name
#: also carries a 1568-byte kct (~2.1 KB in base64url, ~2.8 KB once the JSON is encoded).
MAX_SEALED_NAME = 4096
MAX_SEALED_NAME_V2 = 8192
MAX_BLOB_HEADER = 2048
MAX_BLOB_HEADER_V2 = 4096
#: The size buckets a sensitive file's row records, never its own size.
_BUCKETS = (64 * 1024, 256 * 1024, 1024 * 1024, 4 * 1024 * 1024, 16 * 1024 * 1024)


def name_info(conversation, attachment_id, uploader_id) -> str:
    return f"canopy-chat/v1/file-name|{conversation}|{attachment_id}|{uploader_id}"


def blob_info(conversation, attachment_id, uploader_id) -> str:
    return f"canopy-chat/v1/file-bytes|{conversation}|{attachment_id}|{uploader_id}"


def size_bucket(n: int) -> int:
    """The bucket a file of `n` bytes is recorded as: the first bound at or above it."""
    for bound in _BUCKETS:
        if n <= bound:
            return bound
    return _BUCKETS[-1] * ((n + _BUCKETS[-1] - 1) // _BUCKETS[-1])


def family(content_type: str) -> str:
    """`image/*` for an image, else `application/octet-stream`: enough to choose a
    preview, nothing about the file."""
    return "image/*" if (content_type or "").startswith("image/") else "application/octet-stream"


def plain_key(session_id, attachment_id) -> str:
    """The agent's copy: a key that names the session and attachment, never the file."""
    return f"sessions/{session_id}/{attachment_id}/plain"


def blob_key(session_id, attachment_id) -> str:
    return f"sessions/{session_id}/{attachment_id}/sealed"


# ── the people's copy: shapes canopy-web can check and cannot open ──────────────


class SealedRefused(ValueError):
    """A sealed copy that is not this attachment's, or not an envelope at all."""


def _unb64u(value: str) -> bytes:
    if not isinstance(value, str) or not value or any(c not in _B64U for c in value):
        raise SealedRefused("not base64url")
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError) as exc:
        raise SealedRefused("not base64url") from exc


_B64U = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def _check_binding(body, attachment: Attachment, conversation, *, version: int = 1,
                   key_jwk: dict | None = None) -> None:
    """The envelope is for THIS attachment, its alg is one its version may name (and, given
    the conversation's public key `key_jwk`, one that key receives), its alg's fields are
    the right shape (the registry's check), and policy lets a conversation key receive that
    alg."""
    if not isinstance(body, dict):
        raise SealedRefused("not an envelope")
    want = {"c": str(conversation), "a": str(attachment.pk), "u": str(attachment.uploaded_by_id)}
    for k, v in want.items():
        if body.get(k) != v:
            raise SealedRefused("this envelope is sealed for another file")
    alg = body.get("alg")
    if not isinstance(alg, str) or alg not in _VERSION_ALGS[version]:
        raise SealedRefused(f"not an {' / '.join(sorted(_VERSION_ALGS[version]))} envelope")
    if key_jwk is not None and not crypto_registry.key_takes(alg, key_jwk):
        raise SealedRefused(f"an {alg} envelope is not sealed to this conversation's key")
    if key_jwk is not None and alg == crypto_registry.RSA_OAEP_4096 and body.get("kid") != crypto_registry.kid(key_jwk):
        raise SealedRefused("this envelope is sealed to another RSA key than this conversation's")
    entry = crypto_registry.kem(alg)
    try:
        if any(k not in body for k in entry.fields | {"n"}):
            raise crypto_registry.ShapeError(f"an {alg} envelope has {sorted(entry.fields | {'n'})}")
        entry.check_fields(body, "envelope")
        if len(crypto_registry.unb64u(body["n"])) != 12:
            raise crypto_registry.ShapeError("n must be a 12-byte nonce")
    except crypto_registry.ShapeError as exc:
        raise SealedRefused(f"not an {alg} envelope: {exc}") from None
    try:
        crypto_policy.require("kem", alg, crypto_policy.CONVERSATION, "sealed file")
    except crypto_policy.AlgRefused as exc:
        raise SealedRefused(str(exc)) from None


def check_sealed_name(value: str, attachment: Attachment, conversation, *, key_jwk: dict | None = None) -> str:
    """`value` when it is a `cf1:` / `cf2:` / `cf3:` envelope sealed for THIS attachment
    (conversation, attachment id, uploader); else SealedRefused. canopy-web checks its
    shape only."""
    prefix = next((p for p in _NAME_PREFIXES if isinstance(value, str) and value.startswith(p)), None)
    version = _NAME_PREFIXES.get(prefix, 1)
    limit = MAX_SEALED_NAME if version == 1 else MAX_SEALED_NAME_V2
    if prefix is None or len(value) > limit:
        raise SealedRefused("not a sealed name")
    try:
        body = json.loads(_unb64u(value[len(prefix):]))
    except ValueError as exc:
        raise SealedRefused("not a sealed name") from exc
    _check_binding(body, attachment, conversation, version=version, key_jwk=key_jwk)
    if len(_unb64u(body.get("ct"))) < 17:
        raise SealedRefused("not a sealed name")
    return value


def name_header(value) -> dict | None:
    """The clear header of a stored sealed name (`c`, `a`, `u`, `alg`, `kid` …), never
    opened; None when it is not one. A `cf1:` / `cf2:` header's `alg` is its prefix's."""
    prefix = next((p for p in _NAME_PREFIXES if isinstance(value, str) and value.startswith(p)), None)
    if prefix is None:
        return None
    try:
        body = json.loads(_unb64u(value[len(prefix):]))
    except (ValueError, SealedRefused):
        return None
    return body if isinstance(body, dict) else None


def blob_header(blob: bytes) -> dict | None:
    """The clear header of a sealed blob (`c`, `a`, `u`, `alg`, `kid` …); None when it is not one."""
    if len(blob) < 8 or bytes(blob[:4]) not in _BLOB_MAGICS:
        return None
    (n,) = struct.unpack(">I", blob[4:8])
    try:
        head = json.loads(bytes(blob[8:8 + n]).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return head if isinstance(head, dict) else None


def check_sealed_blob(blob: bytes, attachment: Attachment, conversation, *, max_bytes: int,
                      key_jwk: dict | None = None) -> None:
    """A `cfb1` / `cfb2` / `cfb3` blob sealed for THIS attachment: magic, a header naming it,
    and a ciphertext with its tag; never bigger than `max_bytes`. SealedRefused otherwise."""
    if len(blob) > max_bytes:
        raise SealedRefused("the sealed copy is larger than the limit")
    if len(blob) < 8 or bytes(blob[:4]) not in _BLOB_MAGICS:
        raise SealedRefused("not a sealed file")
    version = _BLOB_MAGICS[bytes(blob[:4])]
    (n,) = struct.unpack(">I", blob[4:8])
    if n <= 0 or n > (MAX_BLOB_HEADER if version == 1 else MAX_BLOB_HEADER_V2) or len(blob) < 8 + n + 16:
        raise SealedRefused("not a sealed file")
    try:
        header = json.loads(blob[8:8 + n].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SealedRefused("not a sealed file") from exc
    _check_binding(header, attachment, conversation, version=version, key_jwk=key_jwk)


def max_blob_bytes(max_upload: int) -> int:
    """The largest sealed copy of a file at the upload limit: its padding (an eighth at
    most, `sealedFiles.ts::paddedLength`), the tag and the header."""
    return max_upload + max_upload // 8 + 4096 + 16 + 8 + MAX_BLOB_HEADER_V2


# ── the agent's copy: held for one turn ─────────────────────────────────────────


def _delete_objects(keys) -> None:
    keys = [k for k in keys if k]
    if not keys or not attachment_storage.is_configured():
        return
    for key in keys:
        try:
            attachment_storage.delete(key)
        except Exception:  # noqa: BLE001 — logged by id-free key only, never a name
            logger.warning("could not delete a private conversation's file object %s", key, exc_info=True)


def delete_objects(keys) -> None:
    """Delete stored objects by key (a re-sealed file's replaced copy), logging a failure."""
    _delete_objects(keys)


def _forget(rows) -> int:
    """Delete the agent's copy of each of `rows` (the object, on commit) and blank what
    the row said about the file. The people's copy stays."""
    pairs = [(r.pk, r.storage_key) for r in rows if r.storage_key or r.filename]
    if not pairs:
        return 0
    Attachment.objects.filter(pk__in=[pk for pk, _ in pairs]).update(filename="", storage_key="")
    keys = [k for _, k in pairs]
    transaction.on_commit(lambda: _delete_objects(keys))
    return len(pairs)


def bind_turn(attachment_ids, turn) -> None:
    """The turn a send's files were claimed for: the one turn whose box may fetch them."""
    if attachment_ids and turn is not None:
        Attachment.objects.filter(pk__in=list(attachment_ids), sensitive=True, turn__isnull=True) \
            .update(turn=turn)


def take_for_runner(attachment: Attachment):
    """The agent's copy, served once: the row is blanked first (so a second request
    finds nothing), the bytes read, and the object deleted however the read went.
    Returns the HttpResponse, or None when it was already taken."""
    if not attachment_storage.is_configured():
        raise HttpError(503, "attachments are not configured on this deployment")
    key, name = attachment.storage_key, attachment.filename
    if not key:
        return None
    won = Attachment.objects.filter(pk=attachment.pk, storage_key=key).update(filename="", storage_key="")
    if not won:
        return None
    try:
        stored = attachment_storage.get(key)
    finally:
        _delete_objects([key])
    response = HttpResponse(stored.body, content_type=stored.content_type)
    # The runner names the file on its box from this, once; safe_filename made it.
    response["Content-Disposition"] = f'inline; filename="{name or "attachment"}"'
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "sandbox"
    response["Cache-Control"] = "no-store"
    return response


def forget_turn(turn) -> int:
    """A turn ended: whatever of its files its box did not fetch is deleted now."""
    return _forget(list(Attachment.objects.filter(turn=turn, sensitive=True)
                        .exclude(storage_key="", filename="")))


def sweep(now=None) -> int:
    """The sensitive deadline (`CANOPY_SENSITIVE_TURN_DEADLINE_SECONDS`) for files: one
    never sent goes whole (both copies), and the agent's copy of one sent goes when its
    turn is over or was never made. Returns how many rows it touched."""
    now = now or timezone.now()
    cutoff = now - timedelta(seconds=int(getattr(settings, "CANOPY_SENSITIVE_TURN_DEADLINE_SECONDS", 3600)))
    unsent = list(Attachment.objects.filter(sensitive=True, sent_at__isnull=True, created_at__lt=cutoff))
    if unsent:
        keys = [k for a in unsent for k in (a.storage_key, a.sealed_blob_key)]
        Attachment.objects.filter(pk__in=[a.pk for a in unsent]).delete()
        transaction.on_commit(lambda: _delete_objects(keys))
    held = (Attachment.objects.filter(sensitive=True, sent_at__isnull=False)
            .exclude(storage_key="", filename=""))
    stale = [a for a in held.select_related("turn")
             if a.turn is None and a.sent_at < cutoff
             or a.turn is not None and a.turn.status in Turn.TERMINAL]
    return len(unsent) + _forget(stale)


def delete_all(rows) -> None:
    """Both copies' objects, on commit, for rows being deleted."""
    keys = [k for a in rows for k in (a.storage_key, a.sealed_blob_key)]
    transaction.on_commit(lambda: _delete_objects(keys))


# ── history: what the people's browsers open ────────────────────────────────────


def history(session) -> list[dict]:
    """The sealed files sent in `session`, each placed at the turn index of the person's
    line it was sent with (its Message, or the transcript row its turn delivered).
    For a reader `sensitivity.reads_content` admits; carries no name."""
    rows = list(Attachment.objects.filter(session=session, sensitive=True, sent_at__isnull=False)
                .exclude(sealed_name__isnull=True).exclude(sealed_blob_key="")
                .order_by("created_at"))
    by_message = {m: i for m, i in Message.objects.filter(
        pk__in=[a.message_id for a in rows if a.message_id]).values_list("pk", "turn_index")}
    turns = [a.turn_id for a in rows if a.turn_id and a.message_id is None]
    by_turn: dict = {}
    for tid, idx in (Message.objects.filter(session=session, role=Message.USER, source_turn_id__in=turns)
                     .order_by("turn_index").values_list("source_turn_id", "turn_index")):
        by_turn.setdefault(tid, idx)
    return [{
        "id": a.pk,
        "turn_index": by_message.get(a.message_id) if a.message_id else by_turn.get(a.turn_id),
        "uploaded_by": a.uploaded_by_id,
        "family": family(a.content_type),
        "size_bucket": a.size_bytes,
        "sealed_name": a.sealed_name,
    } for a in rows]
