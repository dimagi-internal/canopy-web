"""A v3 connection's wire format, as canopy-web checks it: the RSA grant statement and the
writer signatures that replace v1's writer MACs.

The normative definition is `docs/vault/connections-v3/connections_v3_reference.py` (vectors
beside it). v3 is v1 (`wire.py`) with zk-v3's registry in place of fixed P-256: the envelopes
are `zks3` (an alg per entry), the statement is signed `rsa-pss-4096` by the owner's RSA key
and names canopy-web by its two RSA kids, and a writer SIGNS each write instead of MACing each
entry (RSA has no key agreement to MAC with). Unlike a v1 MAC, canopy-web can verify every v3
writer signature, since it needs only the writer's public key.

Pure functions: whom to trust (the owner's key, canopy-web's kids, a vouched machine) is the
caller's, from the statement and the database (`recipients.writer_provable_v3`).
"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable

from apps.agents.credentials import zk, zk_seal
from apps.agents.credentials.zk import ZkError
from apps.common import crypto_registry as reg

from . import wire
from .wire import WireError

STATEMENT_PREFIX = "canopy-connections/v3/grant|"
ENVELOPE_PREFIX = "canopy-connections/v3/envelope|"
#: What signs a v3 statement: the owner's RSA person key.
STATEMENT_SIG_ALGS = frozenset({reg.RSA_PSS_4096})

_STATEMENT_KEYS = {"account_id", "agents", "by_kid", "connection", "endorsers", "my_computers", "sig_alg", "v",
                   "version"}
#: canopy-web's recipient and signing keys: both or neither.
_SERVER_KEYS = {"canopy_web", "canopy_web_signer"}
_SIG_KEYS = {"v", "by", "sig_alg", "expect", "entries", "sig"}


def is_v3_statement(st) -> bool:
    return isinstance(st, dict) and st.get("v") == 3


def is_v3_sig(sig) -> bool:
    return isinstance(sig, dict) and sig.get("v") == 3


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


# ---- the grant statement (reference §3) -------------------------------------------------

def statement_msg(st: dict) -> bytes:
    return (STATEMENT_PREFIX + canonical(st)).encode()


def _bad_statement(detail: str) -> WireError:
    return WireError(422, "bad_statement", f"grant statement: {detail}")


def check_statement(st: dict, *, connection_id, account_id: str) -> dict:
    """`st` if it is a well-formed v3 statement about THIS connection and account; 422
    `bad_statement` otherwise. Its signature and agents are the caller's to judge."""
    if not isinstance(st, dict) or not _STATEMENT_KEYS <= set(st) <= _STATEMENT_KEYS | _SERVER_KEYS:
        raise _bad_statement(f"a v3 statement has exactly {sorted(_STATEMENT_KEYS)}"
                             f" and optionally both of {sorted(_SERVER_KEYS)}")
    if type(st["v"]) is not int or st["v"] != 3:
        raise _bad_statement("v must be 3")
    if st["sig_alg"] not in STATEMENT_SIG_ALGS:
        raise _bad_statement(f"sig_alg must be one of {sorted(STATEMENT_SIG_ALGS)}")
    if not isinstance(st["by_kid"], str) or not wire._JKT.fullmatch(st["by_kid"]):
        raise _bad_statement("by_kid must be a 43-character thumbprint")
    present = _SERVER_KEYS & set(st)
    if present and present != _SERVER_KEYS:
        raise _bad_statement("canopy_web and canopy_web_signer come together")
    for k in sorted(present):
        if not (isinstance(st[k], str) and wire._JKT.fullmatch(st[k])):
            raise _bad_statement(f"{k} must be a 43-character thumbprint when present")
    if type(st["version"]) is not int or st["version"] < 1:
        raise _bad_statement("version must be a whole number of at least 1")
    if not isinstance(st["account_id"], str) or not wire._ACCOUNT_ID.fullmatch(st["account_id"]):
        raise _bad_statement("account_id must be 1-255 printable ASCII characters without quotes or backslashes")
    if st["account_id"] != account_id:
        raise _bad_statement("it names another account")
    if st["connection"] != str(uuid.UUID(str(connection_id))):
        raise _bad_statement("it names another connection")
    wire._sorted_unique(st["agents"], wire._AGENT_PK, "agents")
    wire._sorted_unique(st["my_computers"], wire._JKT, "my_computers")
    wire._sorted_unique(st["endorsers"], wire._JKT, "endorsers", limit=wire._MAX_ENDORSERS)
    return st


def verify_statement(st: dict, sig: str, owner_rsa_jwk: dict) -> bool:
    """Is `sig` the owner's signature over `st`, by the key `owner_rsa_jwk` (the one canopy-web
    holds for the owner, never one the statement supplies)? Never raises."""
    try:
        if not is_v3_statement(st) or st.get("sig_alg") not in STATEMENT_SIG_ALGS:
            return False
        if st.get("by_kid") != reg.kid(owner_rsa_jwk):
            return False
        msg = statement_msg(st)
    except (reg.ShapeError, TypeError, ValueError, KeyError):
        return False
    return reg.verify(st["sig_alg"], msg, sig, owner_rsa_jwk)


# ---- writer signatures (reference §4) ---------------------------------------------------

def entry_digest(entry: dict) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def sealed_entries(value: str) -> list[dict]:
    """The recipient entries of a `zks3:` value, as stored; empty when it is not one."""
    if not isinstance(value, str) or not value.startswith(zk_seal.SEALED_V3_PREFIX):
        return []
    try:
        return json.loads(zk.b64u_bytes(value[len(zk_seal.SEALED_V3_PREFIX):], "value_zk"))["r"]
    except (ValueError, KeyError, TypeError, ZkError):
        return []


def signed_entries(value: str) -> list[dict]:
    """`[{kind, target, digest}]` of every entry of `value`, sorted: what a writer signs."""
    return sorted(({"kind": e["kind"], "target": e["target"], "digest": entry_digest(e)}
                   for e in sealed_entries(value)), key=lambda e: (e["kind"], e["target"]))


def envelope_msg(binding: str, name: str, by: dict, sig_alg: str, expect: str, entries: list) -> bytes:
    return (ENVELOPE_PREFIX + canonical({"binding": binding, "by": by, "entries": entries, "expect": expect,
                                         "name": name, "sig_alg": sig_alg, "v": 3})).encode()


def _bad_sig(detail: str) -> WireError:
    return WireError(422, "bad_writer_sig", f"writer sig: {detail}")


def check_writer_sig(value: str, sig: dict) -> dict:
    """`sig` if its structure fits the `zks3` envelope `value`: a writer named by its key, a
    registry signature alg that key makes, and every entry of `value` listed with its digest
    (more may be listed: a recipient dropped since). 422 `bad_writer_sig`. Whether the signature
    verifies, and whether the writer may write, is `writer_verifies` and the caller's."""
    if not isinstance(sig, dict) or set(sig) != _SIG_KEYS or sig["v"] != 3:
        raise _bad_sig(f"a v3 writer sig is exactly {sorted(_SIG_KEYS)}, v 3")
    by = sig["by"]
    if not isinstance(by, dict) or set(by) != {"kind", "target", "public_jwk"}:
        raise _bad_sig("by must be an object with exactly ['kind', 'public_jwk', 'target']")
    try:
        key = reg.sig(sig["sig_alg"])
        if reg.key_type(by["public_jwk"]) != key.key_kty:
            raise _bad_sig(f"by.public_jwk is not a key that makes {sig['sig_alg']}")
        if len(reg.unb64u(sig["sig"])) != key.sig_len:
            raise _bad_sig("sig is not the length its alg makes")
    except reg.ShapeError as exc:
        raise _bad_sig(str(exc)) from None
    if by["kind"] == "member":
        if not isinstance(by["target"], str) or not wire._AGENT_PK.fullmatch(by["target"]):
            raise _bad_sig("a member writer's target must be a user id")
    elif by["kind"] == "device":
        if not isinstance(by["target"], str) or not wire._JKT.fullmatch(by["target"]):
            raise _bad_sig("a device writer's target must be a key thumbprint")
    else:
        raise _bad_sig("by.kind must be device or member")
    if not isinstance(sig["expect"], str) or not (sig["expect"] == "" or wire._DIGEST.fullmatch(sig["expect"])):
        raise _bad_sig("expect must be a sealed digest (64 lower-case hex) or empty")
    entries = sig["entries"]
    if not isinstance(entries, list) or len(entries) > zk_seal.MAX_RECIPIENTS:
        raise _bad_sig(f"entries must be a list of at most {zk_seal.MAX_RECIPIENTS}")
    for i, e in enumerate(entries):
        if (not isinstance(e, dict) or set(e) != {"kind", "target", "digest"}
                or not all(isinstance(e[k], str) for k in e) or not wire._DIGEST.fullmatch(e["digest"])):
            raise _bad_sig(f"entries[{i}] must be exactly {{kind, target, digest}}")
    keys = [(e["kind"], e["target"]) for e in entries]
    if keys != sorted(set(keys)):
        raise _bad_sig("entries must be sorted by (kind, target), once each")
    if not isinstance(value, str) or not value.startswith(zk_seal.SEALED_V3_PREFIX):
        raise _bad_sig("a v3 writer sig goes with a zks3 envelope")
    written = signed_entries(value)
    if not written:
        raise _bad_sig("the envelope is not a sealed value")
    if any(e not in entries for e in written):
        raise _bad_sig("entries must list every recipient of the envelope with its digest")
    return sig


def writer_verifies(value: str, sig: dict, *, binding: str, name: str, kind: str, target: str) -> bool:
    """The recipient `(kind, target)`'s check of a shape-checked sig: its own entry is listed as
    it is stored, and the signature verifies under `sig.by.public_jwk`. Whose key that is may
    write is the caller's to decide. Never raises."""
    try:
        mine = next((e for e in sealed_entries(value) if (e.get("kind"), e.get("target")) == (kind, target)), None)
        if mine is None:
            return False
        if {"kind": kind, "target": target, "digest": entry_digest(mine)} not in sig["entries"]:
            return False
        msg = envelope_msg(binding, name, sig["by"], sig["sig_alg"], sig["expect"], sig["entries"])
        return reg.verify(sig["sig_alg"], msg, sig["sig"], sig["by"]["public_jwk"])
    except (KeyError, TypeError, ValueError, reg.ShapeError):
        return False


def signature_verifies(value: str, sig: dict, *, binding: str, name: str) -> bool:
    """A shape-checked sig's signature over what it lists, whoever reads it: the check canopy-web
    makes when it stores a write (every entry of `value` is listed, `check_writer_sig`), where a
    reader makes `writer_verifies` for its own entry. Never raises."""
    try:
        msg = envelope_msg(binding, name, sig["by"], sig["sig_alg"], sig["expect"], sig["entries"])
        return reg.verify(sig["sig_alg"], msg, sig["sig"], sig["by"]["public_jwk"])
    except (KeyError, TypeError, ValueError, reg.ShapeError):
        return False


def check_entry_keys(value: str, keys: dict[tuple[str, str], tuple[dict, str]], what: str) -> None:
    """Each entry of the `zks3` value `value` is made to the key canopy-web holds for its
    recipient: `keys[(kind, target)] = (public JWK, alg)`, its alg exactly that one (so no entry to
    a holder of an RSA key is `ecdh-es`) and an RSA entry naming that key's kid. Which recipients
    may be there at all is the caller's (`foreign_reader`). 422 `zk_wrong_key_alg`."""
    for e in sealed_entries(value):
        jwk, alg = keys.get((e.get("kind"), e.get("target")), (None, ""))
        if jwk is None:
            continue
        if e.get("alg") != alg:
            raise WireError(422, "zk_wrong_key_alg", f"{what}: the entry for {e.get('kind')} {e.get('target')} "
                                                     f"must be {alg}")
        if alg == reg.RSA_OAEP_4096 and e.get("kid") != reg.kid(jwk):
            raise WireError(422, "zk_wrong_key_alg", f"{what}: the entry for {e.get('kind')} {e.get('target')} "
                                                     "is sealed to another RSA key")


def writer_sig(value: str, *, binding: str, name: str, expect: str, by_kind: str, by_target: str,
               public_jwk: dict, sign: Callable[[bytes], bytes]) -> dict:
    """The sig stored beside the `zks3` envelope `value`. `sign(msg) -> signature bytes` by the key
    `public_jwk` (its alg from the key: rsa-pss-4096 for RSA)."""
    sig_alg = reg.sig_for_key(public_jwk)
    by = {"kind": by_kind, "target": by_target, "public_jwk": public_jwk}
    entries = signed_entries(value)
    msg = envelope_msg(binding, name, by, sig_alg, expect, entries)
    return {"v": 3, "by": by, "sig_alg": sig_alg, "expect": expect, "entries": entries, "sig": reg.b64u(sign(msg))}
