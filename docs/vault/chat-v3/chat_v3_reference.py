"""Canopy sensitive conversations v3 (algorithm-agile, RSA-4096) — REFERENCE implementation +
test-vector generator.

Normative definition of `cc3:` messages, the RSA conversation-key wrap, and private
attachments `cf3:` / `cfb3`. Every implementation (the browser's sealedChat.ts and
sealedFiles.ts, canopy-web's shape checks, the canopy CLI) must agree with
`chat_v3_vectors.json`. It is chat-v1 (`apps/canopy_sessions/conversation_keys.py`,
`apps/canopy_sessions/private_attachments.py`, pinned by docs/vault/chat-v1/) with the
registry envelope of zk-v3 §2 (docs/vault/zk-v3/zk_v3_reference.py) in place of the fixed
"ecdh-es" one, and every info string made by zk-v3's v3_info. chat-v2 (hybrid) stays
defined and dormant. Design: docs/architecture/vault-crypto.md.

1. THE CONVERSATION KEY is a P-256 key (as v1) or an RSA-4096 key (zk-v3 §0). Its public
   half is `SessionKey.public_jwk`, an EC or RSA JWK; messages are sealed with the alg
   that key receives ("ecdh-es" / "rsa-oaep-4096"). Its private half, as wrapped:
            P-256:     the 32-byte scalar (as v1)
            RSA-4096:  its PKCS#8 DER (RFC 5208, PrivateKeyInfo, with the CRT values)
   A reader learns which from `SessionKey.public_jwk`'s kty, never from the length.

2. CONVERSATION-KEY WRAP to a person (one per person, `SessionKeyWrap`), when the
   person's vault key is RSA:
            info = v3_info("canopy-chat/v1/wrap|{conversation}|{user_id}", "rsa-oaep-4096")
            wrap = zk-v3 §2's {"alg":"rsa-oaep-4096","kid","wk","n","ct"}, aad = info,
                   plaintext = §1's private half
   The wrap's alg follows the PERSON's key, the plaintext the CONVERSATION's key: an EC
   conversation key may be wrapped RSA to an RSA person, and the reverse. (A wrap to a
   person whose key is P-256 stays chat-v1's "ecdh-es" wrap with v1 info.)

3. MESSAGE `cc3:` — the words of one stored message, sealed to the conversation key:
            info = v3_info("canopy-chat/v1/message|{conversation}|{turn_index}" + ("|{role}" if bound), alg)
            store = "cc3:" + b64u(JSON {"c": conversation, "i": turn_index, "r": role (when bound),
                                        **zk-v3 §2 envelope(alg, aad = info)})
   plaintext = compact JSON {"content","plaintext"} with sorted keys, as v1. The alg is
   per envelope, from the registry. A reader checks c, i and r exactly as v1.

4. ATTACHMENT NAME `cf3:`:
            info  = v3_info("canopy-chat/v1/file-name|{conversation}|{attachment}|{uploader}", alg)
            store = "cf3:" + b64u(JSON {"c","a","u", **envelope}),
                    plaintext = compact JSON {"name","type","size"}

5. ATTACHMENT BYTES `cfb3`:
            info   = v3_info("canopy-chat/v1/file-bytes|{conversation}|{attachment}|{uploader}", alg)
            header = compact JSON {"c","a","u", **envelope without "ct"}
            blob   = b"cfb3" || uint32 BE len(header) || header || AES-GCM(KEK, n, padded, aad=info)
   `padded` is the file padded with zeros exactly as v1 (sealedFiles.ts::paddedLength).

Why new prefixes when cc1 already names its alg: a v1 reader checks alg == "ecdh-es"
and would refuse an RSA cc1 anyway, but a bumped prefix makes the refusal happen before
any parse, and keeps cc1 / cf1 / cfb1 meaning exactly what stored rows mean today.

VECTORS: RSA-OAEP is randomized. As in zk-v3, the OAEP seeds are pinned here only; other
implementations check the decrypt side (fixed private key, stored envelope, expected
plaintext) and round-trip their own writer.
"""
from __future__ import annotations

import importlib.util
import json
import struct
import sys
from pathlib import Path


def _load_zk_v3():
    path = Path(__file__).resolve().parent.parent / "zk-v3" / "zk_v3_reference.py"
    spec = importlib.util.spec_from_file_location("zk_v3_reference", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


zk3 = _load_zk_v3()
b64u, unb64u = zk3.b64u, zk3.unb64u
ALG_RSA_OAEP, ALG_ECDH_ES = zk3.ALG_RSA_OAEP, zk3.ALG_ECDH_ES

MESSAGE_PREFIX, NAME_PREFIX, BLOB_MAGIC = "cc3:", "cf3:", b"cfb3"


def message_info(conversation, index, alg, role=None) -> str:
    base = f"canopy-chat/v1/message|{conversation}|{index}" + (f"|{role}" if role else "")
    return zk3.v3_info(base, alg)


def wrap_info(conversation, user_id, alg=ALG_RSA_OAEP) -> str:
    return zk3.v3_info(f"canopy-chat/v1/wrap|{conversation}|{user_id}", alg)


def name_info(c, a, u, alg) -> str:
    return zk3.v3_info(f"canopy-chat/v1/file-name|{c}|{a}|{u}", alg)


def blob_info(c, a, u, alg) -> str:
    return zk3.v3_info(f"canopy-chat/v1/file-bytes|{c}|{a}|{u}", alg)


def alg_for(jwk: dict) -> str:
    """The KEM alg a public key receives."""
    return {"RSA": ALG_RSA_OAEP, "EC": ALG_ECDH_ES}[jwk["kty"]]


def _env(env: dict) -> dict:
    return {k: env[k] for k in ("alg", "kid", "wk", "epk", "kct", "n", "ct") if k in env}


# --- 1, 2. the conversation key and its wrap -------------------------------------------------------
def private_half(priv) -> bytes:
    if isinstance(priv, zk3.rsa.RSAPrivateKey):
        return priv.private_bytes(zk3.serialization.Encoding.DER, zk3.serialization.PrivateFormat.PKCS8,
                                  zk3.serialization.NoEncryption())
    return priv.private_numbers().private_value.to_bytes(32, "big")


def wrap_conversation_key(conv_priv, conversation, user_id, person_jwk, nonce, **pinned) -> dict:
    info = wrap_info(conversation, user_id)
    return zk3.seal_envelope(ALG_RSA_OAEP, private_half(conv_priv), person_jwk, info, info.encode(), nonce, **pinned)


def open_conversation_key(wrap, conversation, user_id, person_priv, conv_public_jwk):
    info = wrap_info(conversation, user_id, wrap["alg"])
    raw = zk3.open_envelope(wrap, person_priv, info, info.encode())
    if conv_public_jwk["kty"] == "RSA":
        key = zk3.serialization.load_der_private_key(raw, None)
        if zk3.rsa_jwk(key.public_key()) != conv_public_jwk:
            raise ValueError("the wrapped key is not this conversation's")
        return key
    if len(raw) != 32:
        raise ValueError("a P-256 conversation key is a 32-byte scalar")
    key = zk3.ec.derive_private_key(int.from_bytes(raw, "big"), zk3.ec.SECP256R1())
    if zk3.ec_jwk(key.public_key()) != conv_public_jwk:
        raise ValueError("the wrapped key is not this conversation's")
    return key


# --- 3. cc3 ----------------------------------------------------------------------------------------
def envelope(conversation, conv_jwk, index, words, nonce, role=None, **pinned) -> str:
    alg = alg_for(conv_jwk)
    info = message_info(conversation, index, alg, role)
    body = json.dumps(words, sort_keys=True, separators=(",", ":")).encode()
    env = zk3.seal_envelope(alg, body, conv_jwk, info, info.encode(), nonce, **pinned)
    out = {"c": str(conversation), "i": int(index), **({"r": role} if role else {}), **env}
    return MESSAGE_PREFIX + b64u(json.dumps(out, separators=(",", ":")).encode())


def open_message(stored, conversation, conv_priv, index=None, role=None) -> dict:
    if not stored.startswith(MESSAGE_PREFIX):
        raise ValueError("not a cc3 envelope")
    body = json.loads(unb64u(stored[len(MESSAGE_PREFIX):]))
    if body["c"] != str(conversation) or (index is not None and body["i"] != index):
        raise ValueError("this message was sealed at another place")
    if role is not None and body.get("r") is not None and body["r"] != role:
        raise ValueError("this message was sealed as another speaker")
    info = message_info(body["c"], body["i"], body["alg"], body.get("r"))
    return json.loads(zk3.open_envelope(_env(body), conv_priv, info, info.encode()))


# --- 4, 5. attachments -----------------------------------------------------------------------------
def seal_name(meta, c, a, u, conv_jwk, nonce, **pinned) -> str:
    alg = alg_for(conv_jwk)
    info = name_info(c, a, u, alg)
    env = zk3.seal_envelope(alg, json.dumps(meta, separators=(",", ":")).encode(), conv_jwk, info, info.encode(),
                            nonce, **pinned)
    return NAME_PREFIX + b64u(json.dumps({"c": c, "a": a, "u": u, **env}, separators=(",", ":")).encode())


def padded_length(n: int) -> int:
    if n <= 4096:
        return 4096
    step = 2 ** max(9, n.bit_length() - 1 - 3)
    return -(-n // step) * step


def seal_blob(data: bytes, c, a, u, conv_jwk, nonce, **pinned) -> bytes:
    alg = alg_for(conv_jwk)
    info = blob_info(c, a, u, alg)
    padded = data + b"\x00" * (padded_length(len(data)) - len(data))
    env = zk3.seal_envelope(alg, padded, conv_jwk, info, info.encode(), nonce, **pinned)
    head = {"c": c, "a": a, "u": u, **{k: v for k, v in env.items() if k != "ct"}}
    header = json.dumps(head, separators=(",", ":")).encode()
    return BLOB_MAGIC + struct.pack(">I", len(header)) + header + unb64u(env["ct"])


def open_name(stored, c, a, u, conv_priv) -> dict:
    if not stored.startswith(NAME_PREFIX):
        raise ValueError("not a cf3 name")
    body = json.loads(unb64u(stored[len(NAME_PREFIX):]))
    if (body["c"], body["a"], body["u"]) != (c, a, u):
        raise ValueError("this name is sealed for another file")
    info = name_info(c, a, u, body["alg"])
    return json.loads(zk3.open_envelope(_env(body), conv_priv, info, info.encode()))


def open_blob(blob: bytes, c, a, u, conv_priv, size: int) -> bytes:
    if blob[:4] != BLOB_MAGIC:
        raise ValueError("not a cfb3 blob")
    (n,) = struct.unpack(">I", blob[4:8])
    header = json.loads(blob[8:8 + n])
    if (header["c"], header["a"], header["u"]) != (c, a, u):
        raise ValueError("this file is sealed for another attachment")
    info = blob_info(c, a, u, header["alg"])
    env = {**_env(header), "ct": b64u(blob[8 + n:])}
    return zk3.open_envelope(env, conv_priv, info, info.encode())[:size]


# --- vectors ---------------------------------------------------------------------------------------
def vectors() -> dict:
    conversation, user_id, index = "0b7c1d2e-3f40-4a5b-8c6d-7e8f90a1b2c3", "7", 12
    attachment = "6a1f0c2d-1111-4222-8333-944455556666"
    person = zk3.rsa_key_from_label("test-rsa-user")  # zk-v3's person key
    conv = zk3.rsa_key_from_label("test-rsa-conversation")
    conv_ec = zk3._ec("5a" * 32)  # chat-v1's conversation key
    p_jwk, c_jwk, cec_jwk = zk3.rsa_jwk(person.public_key()), zk3.rsa_jwk(conv.public_key()), zk3.ec_jwk(
        conv_ec.public_key())
    h = zk3._h
    nonce_wrap, nonce_msg = bytes.fromhex("000102030405060708090a0b"), bytes.fromhex("0c0d0e0f1011121314151617")
    pins = {k: {"secret": h(f"test-oaep-secret-chat-{k}"), "oaep_seed": h(f"test-oaep-seed-chat-{k}")}
            for k in ("wrap", "wrap-ec", "message", "message-role", "name", "blob")}

    words = {"plaintext": "The patient's name is Ada.", "content": {"text": "The patient's name is Ada."}}
    wrap = wrap_conversation_key(conv, conversation, user_id, p_jwk, nonce_wrap, **pins["wrap"])
    wrap_ec = wrap_conversation_key(conv_ec, conversation, user_id, p_jwk, nonce_wrap, **pins["wrap-ec"])
    sealed = envelope(conversation, c_jwk, index, words, nonce_msg, **pins["message"])
    sealed_role = envelope(conversation, c_jwk, index, words, nonce_msg, role="assistant", **pins["message-role"])
    sealed_ec = envelope(conversation, cec_jwk, index, words, nonce_msg, ephemeral=zk3._ec("4d" * 32))
    meta = {"name": "Ada's scan.png", "type": "image/png", "size": 11}
    data = b"\x89PNG scan!!"
    name = seal_name(meta, conversation, attachment, user_id, c_jwk, nonce_wrap, **pins["name"])
    blob = seal_blob(data, conversation, attachment, user_id, c_jwk, nonce_msg, **pins["blob"])

    # Self-checks: the person path end to end, and every binding.
    opened = open_conversation_key(wrap, conversation, user_id, person, c_jwk)
    assert private_half(opened) == private_half(conv)
    assert private_half(open_conversation_key(wrap_ec, conversation, user_id, person, cec_jwk)) == bytes.fromhex(
        "5a" * 32)
    assert open_message(sealed, conversation, opened, index) == words
    assert open_message(sealed_role, conversation, opened, index, "assistant") == words
    assert open_message(sealed_ec, conversation, conv_ec, index) == words
    assert open_name(name, conversation, attachment, user_id, conv) == meta
    assert open_blob(blob, conversation, attachment, user_id, conv, 11) == data
    zk3._must_fail(
        lambda: open_conversation_key(wrap, conversation, "8", person, c_jwk),
        lambda: open_conversation_key(wrap, conversation, user_id, conv, c_jwk),
        lambda: open_conversation_key(wrap, conversation, user_id, person, cec_jwk),
        lambda: open_message(sealed, conversation, person, index),
        lambda: open_message(sealed, conversation, conv, index + 1),
        lambda: open_message(sealed_role, conversation, conv, index, "user"),
        lambda: open_message("cc1:" + sealed[4:], conversation, conv, index),
        lambda: open_name(name, conversation, "another", user_id, conv),
        lambda: open_blob(blob, conversation, attachment, "8", conv, 11),
    )
    msg_body = json.loads(unb64u(sealed[4:]))
    msg_kek = zk3.rsa_kek(pins["message"]["secret"], unb64u(msg_body["wk"]), zk3.kid(c_jwk),
                          message_info(conversation, index, ALG_RSA_OAEP))

    return {
        "format": "canopy-chat/v3",
        "inputs": {
            "conversation": conversation, "user_id": user_id, "turn_index": index, "attachment": attachment,
            "user_rsa_label": "test-rsa-user", "user_private_jwk": zk3.rsa_private_jwk(person),
            "user_pkcs8_b64u": zk3._pkcs8(person), "user_kid": zk3.kid(p_jwk),
            "conversation_rsa_label": "test-rsa-conversation",
            "conversation_private_jwk": zk3.rsa_private_jwk(conv),
            "conversation_pkcs8_b64u": zk3._pkcs8(conv), "conversation_kid": zk3.kid(c_jwk),
            "conversation_ec_priv_scalar_hex": "5a" * 32, "conversation_ec_pub_jwk": cec_jwk,
            "ephemeral_message_ec_scalar_hex": "4d" * 32,
            "oaep_pins_hex": {k: {kk: vv.hex() for kk, vv in v.items()} for k, v in pins.items()},
            "nonce_wrap_hex": nonce_wrap.hex(), "nonce_message_hex": nonce_msg.hex(),
            "words": words, "meta": meta, "bytes_b64u": b64u(data),
        },
        "outputs": {
            "wrap_info": wrap_info(conversation, user_id),
            "message_info": message_info(conversation, index, ALG_RSA_OAEP),
            "message_info_with_role": message_info(conversation, index, ALG_RSA_OAEP, "assistant"),
            "message_info_ec": message_info(conversation, index, ALG_ECDH_ES),
            "name_info": name_info(conversation, attachment, user_id, ALG_RSA_OAEP),
            "blob_info": blob_info(conversation, attachment, user_id, ALG_RSA_OAEP),
            "wrap": wrap,
            "wrap_of_ec_key": wrap_ec,
            "sealed": sealed,
            "sealed_kek_hex": msg_kek.hex(),
            "sealed_with_role": sealed_role,
            "sealed_ec": sealed_ec,
            "sealed_name": name,
            "blob_b64u": b64u(blob),
        },
    }


if __name__ == "__main__":
    json.dump(vectors(), sys.stdout, indent=2)
    print()
