"""Canopy sensitive conversations v2 (hybrid post-quantum) — REFERENCE implementation +
test-vector generator.

Normative definition of `cc2:` messages, the v2 conversation-key wrap, and private
attachments `cf2:` / `cfb2`. Every implementation (the browser's sealedChat.ts and
sealedFiles.ts, canopy-web's shape checks, the canopy CLI) must agree with
`chat_v2_vectors.json`. It is chat-v1 (`apps/canopy_sessions/conversation_keys.py`,
`apps/canopy_sessions/private_attachments.py`, pinned by docs/vault/chat-v1/) with
the hybrid KEM of zk-v2 §1 (docs/vault/zk-v2/zk_v2_reference.py) in place of
"ecdh-es", and every info string's "canopy-chat/v1/" replaced by "canopy-chat/v2/".
Dormant: no policy allows it (docs/architecture/vault-crypto.md § The registry).

1. THE CONVERSATION KEY is a hybrid pair: a P-256 key (`SessionKey.public_jwk`, as v1)
   and an ML-KEM-1024 key (its `ek`, named by kem_kt; the private half kept as the
   64-byte seed). Its private half, as wrapped, is
            scalar(32) || seed(64)          (96 bytes)

2. CONVERSATION-KEY WRAP to a person (one per person, `SessionKeyWrap`):
            info = "canopy-chat/v2/wrap|{conversation}|{user_id}"
            wrap = zk-v2 §3's object: {"alg":"ecdh-es+mlkem1024","epk","kct","n","ct"},
                   to the person's (Q, ek), plaintext = §1's 96 bytes (ct is 112 bytes)
   A reader that opens 32 bytes instead has a classical conversation key wrapped
   hybrid to them (allowed: it is still a 32-byte P-256 scalar); 96 bytes is a hybrid
   conversation key. Any other length is refused.

3. MESSAGE `cc2:` — the words of one stored message, sealed to the conversation key:
            info = "canopy-chat/v2/message|{conversation}|{turn_index}" + ("|{role}" if bound)
            env  = zk-v2 §1 to the conversation's (Q, ek), plaintext = compact JSON
                   {"content", "plaintext"} (sorted keys, as v1), aad = info
            store = "cc2:" + b64u(JSON {"c": conversation, "i": turn_index, "r": role (when bound),
                                        "alg": "ecdh-es+mlkem1024", "epk", "kct", "n", "ct"})
   The prefix is bumped (not only `alg`) so a v1-only reader refuses it by prefix and
   never half-parses it. A reader checks c, i and r exactly as v1.

4. ATTACHMENT NAME `cf2:`:
            info  = "canopy-chat/v2/file-name|{conversation}|{attachment}|{uploader}"
            store = "cf2:" + b64u(JSON {"c","a","u","alg","epk","kct","n","ct"}),
                    plaintext = compact JSON {"name","type","size"}

5. ATTACHMENT BYTES `cfb2`:
            info   = "canopy-chat/v2/file-bytes|{conversation}|{attachment}|{uploader}"
            header = compact JSON {"c","a","u","alg","epk","kct","n"}
            blob   = b"cfb2" || uint32 BE len(header) || header || AES-GCM(KEK, n, padded, aad=info)
   `padded` is the file padded with zeros exactly as v1 (sealedFiles.ts::paddedLength).

Ambiguities in the design doc this file resolves: the wrap's info is v1's with
"/v1/" → "/v2/" (`v2_info`), as for vault wraps; the hybrid conversation key's
wrapped plaintext is scalar || seed (96 bytes) and a 32-byte plaintext (classical
key, hybrid wrap) is also read; cc2 keeps v1's field order with kct after epk.

VECTORS fix every ephemeral P-256 scalar, every ML-KEM encapsulation randomness m and
every nonce, through zk-v2's vector-only `_encaps_internal` (see zk_v2_reference.py
for why); the generator checks each kct decapsulates, with the library, to its ss.
"""
from __future__ import annotations

import importlib.util
import json
import struct
import sys
from pathlib import Path



def _load_zk_v2():
    path = Path(__file__).resolve().parent.parent / "zk-v2" / "zk_v2_reference.py"
    spec = importlib.util.spec_from_file_location("zk_v2_reference", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


zk2 = _load_zk_v2()
b64u, unb64u, ALG_HYBRID = zk2.b64u, zk2.unb64u, zk2.ALG_HYBRID

MESSAGE_PREFIX, NAME_PREFIX, BLOB_MAGIC = "cc2:", "cf2:", b"cfb2"


def message_info(conversation, index, role=None) -> str:
    base = zk2.v2_info(f"canopy-chat/v1/message|{conversation}|{index}")
    return f"{base}|{role}" if role else base


def wrap_info(conversation, user_id) -> str:
    return zk2.v2_info(f"canopy-chat/v1/wrap|{conversation}|{user_id}")


def name_info(c, a, u) -> str:
    return zk2.v2_info(f"canopy-chat/v1/file-name|{c}|{a}|{u}")


def blob_info(c, a, u) -> str:
    return zk2.v2_info(f"canopy-chat/v1/file-bytes|{c}|{a}|{u}")


# --- 2. the conversation key's wrap -------------------------------------------------------------
def wrap_conversation_key(scalar: bytes, seed: bytes, conversation, user_id, user_pub, user_ek, e, m, nonce) -> dict:
    return zk2.wrap_hybrid(scalar + seed, user_pub, user_ek, wrap_info(conversation, user_id), e, m, nonce)


def open_conversation_key(wrap, conversation, user_id, user_priv, user_seed) -> tuple[bytes, bytes | None]:
    """(P-256 scalar, ML-KEM seed or None for a classical conversation key)."""
    raw = zk2.unwrap_hybrid(wrap, user_priv, user_seed, wrap_info(conversation, user_id))
    if len(raw) == 32:
        return raw, None
    if len(raw) == 96:
        return raw[:32], raw[32:]
    raise ValueError("a conversation key is 32 or 96 bytes")


# --- 3. cc2 -------------------------------------------------------------------------------------
def envelope(conversation, conv_pub, conv_ek, index, words, e, m, nonce, role=None) -> str:
    body = json.dumps(words, sort_keys=True, separators=(",", ":")).encode()
    sealed = zk2.wrap_hybrid(body, conv_pub, conv_ek, message_info(conversation, index, role), e, m, nonce)
    out = {"c": str(conversation), "i": int(index), **({"r": role} if role else {}), **sealed}
    return MESSAGE_PREFIX + b64u(json.dumps(out, separators=(",", ":")).encode())


def open_envelope(stored, conversation, conv_priv, conv_seed, index=None, role=None) -> dict:
    if not stored.startswith(MESSAGE_PREFIX):
        raise ValueError("not a cc2 envelope")
    body = json.loads(unb64u(stored[len(MESSAGE_PREFIX):]))
    if body["c"] != str(conversation) or (index is not None and body["i"] != index):
        raise ValueError("this message was sealed at another place")
    if role is not None and body.get("r") is not None and body["r"] != role:
        raise ValueError("this message was sealed as another speaker")
    wrap = {k: body[k] for k in ("alg", "epk", "kct", "n", "ct")}
    return json.loads(zk2.unwrap_hybrid(wrap, conv_priv, conv_seed, message_info(body["c"], body["i"], body.get("r"))))


# --- 4, 5. attachments ---------------------------------------------------------------------------
def seal_name(meta, c, a, u, conv_pub, conv_ek, e, m, nonce) -> str:
    head = zk2.wrap_hybrid(json.dumps(meta, separators=(",", ":")).encode(), conv_pub, conv_ek,
                           name_info(c, a, u), e, m, nonce)
    return NAME_PREFIX + b64u(json.dumps({"c": c, "a": a, "u": u, **head}, separators=(",", ":")).encode())


def padded_length(n: int) -> int:
    if n <= 4096:
        return 4096
    step = 2 ** max(9, n.bit_length() - 1 - 3)
    return -(-n // step) * step


def seal_blob(data: bytes, c, a, u, conv_pub, conv_ek, e, m, nonce) -> bytes:
    padded = data + b"\x00" * (padded_length(len(data)) - len(data))
    w = zk2.wrap_hybrid(padded, conv_pub, conv_ek, blob_info(c, a, u), e, m, nonce)
    header = json.dumps({"c": c, "a": a, "u": u, "alg": w["alg"], "epk": w["epk"], "kct": w["kct"], "n": w["n"]},
                        separators=(",", ":")).encode()
    return BLOB_MAGIC + struct.pack(">I", len(header)) + header + unb64u(w["ct"])


def open_name(stored, c, a, u, conv_priv, conv_seed) -> dict:
    if not stored.startswith(NAME_PREFIX):
        raise ValueError("not a cf2 name")
    body = json.loads(unb64u(stored[len(NAME_PREFIX):]))
    if (body["c"], body["a"], body["u"]) != (c, a, u):
        raise ValueError("this name is sealed for another file")
    wrap = {k: body[k] for k in ("alg", "epk", "kct", "n", "ct")}
    return json.loads(zk2.unwrap_hybrid(wrap, conv_priv, conv_seed, name_info(c, a, u)))


def open_blob(blob: bytes, c, a, u, conv_priv, conv_seed, size: int) -> bytes:
    if blob[:4] != BLOB_MAGIC:
        raise ValueError("not a cfb2 blob")
    (n,) = struct.unpack(">I", blob[4:8])
    header = json.loads(blob[8:8 + n])
    if (header["c"], header["a"], header["u"]) != (c, a, u):
        raise ValueError("this file is sealed for another attachment")
    wrap = {"alg": header["alg"], "epk": header["epk"], "kct": header["kct"], "n": header["n"],
            "ct": b64u(blob[8 + n:])}
    return zk2.unwrap_hybrid(wrap, conv_priv, conv_seed, blob_info(c, a, u))[:size]


# --- vectors -------------------------------------------------------------------------------------
def vectors() -> dict:
    priv, seed_of, m_of = zk2._priv, zk2._seed, zk2._m
    conversation, user_id, index = "0b7c1d2e-3f40-4a5b-8c6d-7e8f90a1b2c3", "7", 12
    attachment = "6a1f0c2d-1111-4222-8333-944455556666"
    conv, person = priv("5a" * 32), priv("3c" * 32)
    e_wrap, e_msg, e_name, e_blob = priv("2e" * 32), priv("4d" * 32), priv("5e" * 32), priv("6f" * 32)
    conv_seed, user_seed = seed_of("test-conversation-mlkem-seed"), seed_of("test-user-mlkem-seed")
    conv_ek, user_ek = zk2.kem_public(conv_seed), zk2.kem_public(user_seed)
    m_wrap, m_msg = m_of("test-encaps-chat-wrap"), m_of("test-encaps-chat-message")
    m_name, m_blob = m_of("test-encaps-file-name"), m_of("test-encaps-file-bytes")
    nonce_wrap, nonce_msg = bytes.fromhex("000102030405060708090a0b"), bytes.fromhex("0c0d0e0f1011121314151617")
    for seed, ek, m in ((user_seed, user_ek, m_wrap), (conv_seed, conv_ek, m_msg),
                        (conv_seed, conv_ek, m_name), (conv_seed, conv_ek, m_blob)):
        ss, kct = zk2._encaps_internal(ek, m)
        assert zk2.kem_private(seed).decapsulate(kct) == ss, "Encaps_internal disagrees with the library"

    scalar = conv.private_numbers().private_value.to_bytes(32, "big")
    words = {"plaintext": "The patient's name is Ada.", "content": {"text": "The patient's name is Ada."}}
    wrap = wrap_conversation_key(scalar, conv_seed, conversation, user_id, person.public_key(), user_ek,
                                 e_wrap, m_wrap, nonce_wrap)
    sealed = envelope(conversation, conv.public_key(), conv_ek, index, words, e_msg, m_msg, nonce_msg)
    sealed_role = envelope(conversation, conv.public_key(), conv_ek, index, words, e_msg, m_msg, nonce_msg,
                           role="assistant")
    meta = {"name": "Ada's scan.png", "type": "image/png", "size": 11}
    data = b"\x89PNG scan!!"
    name = seal_name(meta, conversation, attachment, user_id, conv.public_key(), conv_ek, e_name, m_name, nonce_wrap)
    blob = seal_blob(data, conversation, attachment, user_id, conv.public_key(), conv_ek, e_blob, m_blob, nonce_msg)

    # Self-checks: the person path end to end, and every binding.
    assert open_conversation_key(wrap, conversation, user_id, person, user_seed) == (scalar, conv_seed)
    assert open_envelope(sealed, conversation, conv, conv_seed, index) == words
    assert open_envelope(sealed_role, conversation, conv, conv_seed, index, "assistant") == words
    assert open_name(name, conversation, attachment, user_id, conv, conv_seed) == meta
    assert open_blob(blob, conversation, attachment, user_id, conv, conv_seed, 11) == data
    zk2._must_fail(
        lambda: open_conversation_key(wrap, conversation, "8", person, user_seed),
        lambda: open_conversation_key(wrap, conversation, user_id, person, conv_seed),
        lambda: open_envelope(sealed, conversation, conv, user_seed, index),
        lambda: open_envelope(sealed, conversation, person, conv_seed, index),
        lambda: open_envelope(sealed, conversation, conv, conv_seed, index + 1),
        lambda: open_envelope(sealed_role, conversation, conv, conv_seed, index, "user"),
        lambda: open_name(name, conversation, "another", user_id, conv, conv_seed),
        lambda: open_blob(blob, conversation, attachment, "8", conv, conv_seed, 11),
    )

    return {
        "format": "canopy-chat/v2",
        "inputs": {
            "conversation": conversation, "user_id": user_id, "turn_index": index, "attachment": attachment,
            "conversation_priv_scalar_hex": "5a" * 32, "conversation_pub_jwk": zk2.jwk(conv.public_key()),
            "conversation_mlkem_seed_hex": conv_seed.hex(), "conversation_kem_public_b64u": b64u(conv_ek),
            "conversation_kem_kt": zk2.kem_kt(conv_ek),
            "user_priv_scalar_hex": "3c" * 32, "user_pub_jwk": zk2.jwk(person.public_key()),
            "user_mlkem_seed_hex": user_seed.hex(), "user_kem_public_b64u": b64u(user_ek),
            "user_kem_kt": zk2.kem_kt(user_ek),
            "ephemeral_wrap_scalar_hex": "2e" * 32, "ephemeral_message_scalar_hex": "4d" * 32,
            "ephemeral_name_scalar_hex": "5e" * 32, "ephemeral_blob_scalar_hex": "6f" * 32,
            "encaps_m_wrap_hex": m_wrap.hex(), "encaps_m_message_hex": m_msg.hex(),
            "encaps_m_name_hex": m_name.hex(), "encaps_m_blob_hex": m_blob.hex(),
            "nonce_wrap_hex": nonce_wrap.hex(), "nonce_message_hex": nonce_msg.hex(),
            "words": words, "meta": meta, "bytes_b64u": b64u(data),
        },
        "outputs": {
            "wrap_info": wrap_info(conversation, user_id),
            "message_info": message_info(conversation, index),
            "message_info_with_role": message_info(conversation, index, "assistant"),
            "name_info": name_info(conversation, attachment, user_id),
            "blob_info": blob_info(conversation, attachment, user_id),
            "wrap": wrap,
            "sealed": sealed,
            "sealed_with_role": sealed_role,
            "sealed_name": name,
            "blob_b64u": b64u(blob),
        },
    }


if __name__ == "__main__":
    json.dump(vectors(), sys.stdout, indent=2)
    print()
