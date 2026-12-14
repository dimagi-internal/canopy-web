"""Connections v3 (docs/vault/connections-v3/): the vectors' fixed RSA-4096 keys, a KMS stub around
canopy-web's two, and what an owner's browser and a machine send for a v3 share and a v3 write.

Nothing here generates an RSA key: there are four, the vectors' (OWNER, MACHINE, CW, CW_SIGNER), so
one machine per test holds an RSA key and the rest keep their P-256 key (`ecdh-es` in a v3 entry).
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, utils
from django.utils import timezone

from apps.agents.credentials import vault_engine, zk, zk_endorse, zk_seal
from apps.agents.models import AgentVaultEndorsement
from apps.common import crypto_registry as reg
from apps.connections import recipients as rcpt
from apps.connections import wire_v3
from apps.harness import device_keys
from apps.passkeys.models import UserVaultKeyset
from tests.fixtures.connections import _refresh_plain

DIR = Path(__file__).resolve().parents[2] / "docs" / "vault" / "connections-v3"
V = json.loads((DIR / "connections_v3_vectors.json").read_text())
K, E = V["keys"], V["envelope"]
OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32)


def _priv(name: str):
    return serialization.load_der_private_key(reg.unb64u(K[name]["pkcs8_b64u"]), None)


OWNER, MACHINE, CW, CW_SIGNER = (_priv(n) for n in ("owner", "machine", "canopy_web", "canopy_web_signer"))
JWK = {n: K[n]["public_jwk"] for n in ("owner", "machine", "canopy_web", "canopy_web_signer")}
KID = {n: K[n]["kid"] for n in JWK}
PRIV = {"owner": OWNER, "machine": MACHINE, "canopy_web": CW, "canopy_web_signer": CW_SIGNER}
NEW_CLI = {"canopy_version": "0.3.0"}  # reads connections v3


class FakeKms:
    """KMS around the vectors' fixed keys: GetPublicKey, Decrypt (RSAES_OAEP_SHA_256) and Sign
    (RSASSA_PSS_SHA_256 over a digest), with the key spec and usage each alias has."""

    def __init__(self, *, spec="RSA_4096", fail=False):
        self.keys = {"alias/r": (CW, "ENCRYPT_DECRYPT"), "alias/s": (CW_SIGNER, "SIGN_VERIFY")}
        self.spec, self.fail, self.calls = spec, fail, []

    def get_public_key(self, KeyId):  # noqa: N803 — boto3's names
        self.calls.append(("get_public_key", KeyId))
        if self.fail:
            from botocore.exceptions import ClientError  # noqa: PLC0415 — only this stub raises it

            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetPublicKey")
        priv, usage = self.keys[KeyId]
        der = priv.public_key().public_bytes(serialization.Encoding.DER,
                                             serialization.PublicFormat.SubjectPublicKeyInfo)
        return {"PublicKey": der, "KeySpec": self.spec, "KeyUsage": usage}

    def decrypt(self, KeyId, CiphertextBlob, EncryptionAlgorithm):  # noqa: N803
        self.calls.append(("decrypt", KeyId, EncryptionAlgorithm))
        assert EncryptionAlgorithm == "RSAES_OAEP_SHA_256"
        return {"Plaintext": self.keys[KeyId][0].decrypt(CiphertextBlob, OAEP)}

    def sign(self, KeyId, Message, MessageType, SigningAlgorithm):  # noqa: N803
        self.calls.append(("sign", KeyId, MessageType, SigningAlgorithm))
        assert (MessageType, SigningAlgorithm) == ("DIGEST", "RSASSA_PSS_SHA_256")
        return {"Signature": self.keys[KeyId][0].sign(Message, PSS, utils.Prehashed(hashes.SHA256()))}


def p1363(priv: ec.EllipticCurvePrivateKey, msg: bytes) -> bytes:
    """An ES256 signature as WebCrypto makes it: r || s, 32 bytes each."""
    r, s = utils.decode_dss_signature(priv.sign(msg, ec.ECDSA(hashes.SHA256())))
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def rsa_signer(priv):
    return lambda m: priv.sign(m, PSS, hashes.SHA256())


def give_owner_rsa(user, ec_priv) -> dict:
    """`user`'s keyset gains the vectors' owner RSA key, bound by their P-256 key `ec_priv` (zk-v3 §4)."""
    ks = UserVaultKeyset.objects.get(user=user)
    ec_jkt = device_keys.thumbprint(ks.public_jwk)
    binding = {"sig_alg": reg.ES256, "by_kid": ec_jkt,
               "sig": reg.b64u(p1363(ec_priv, zk.rsa_binding_msg(user.pk, ec_jkt, KID["owner"]).encode()))}
    ks.rsa_public_jwk, ks.rsa_kid, ks.rsa_binding = JWK["owner"], KID["owner"], binding
    ks.save(update_fields=["rsa_public_jwk", "rsa_kid", "rsa_binding"])
    return binding


def give_machine_rsa(key, *, cli=NEW_CLI, store="software"):
    """Machine `key` gains the vectors' machine RSA key, approved, and runs a CLI that reads v3."""
    key.rsa_public_jwk, key.rsa_kid, key.rsa_approved_at = JWK["machine"], KID["machine"], timezone.now()
    key.rsa_store = store
    key.save(update_fields=["rsa_public_jwk", "rsa_kid", "rsa_approved_at", "rsa_store"])
    if cli is not None:
        key.runner.health = cli
        key.runner.save(update_fields=["health"])
    return key


def endorse_v3(agent, key, user, ec_priv, *, kid=None, key_alg=reg.RSA_OAEP_4096) -> AgentVaultEndorsement:
    """`user`'s endorsement v3 (es256, by their P-256 key) that machine `key`'s RSA key may read `agent`."""
    kid = kid or key.rsa_kid
    msg = zk_endorse.endorse_msg_v3(agent.pk, "device", kid, key_alg, kid, reg.ES256).encode()
    ks = UserVaultKeyset.objects.get(user=user)
    return AgentVaultEndorsement.objects.update_or_create(
        agent=agent, kind="device", target=kid, endorser=user, key_alg=key_alg,
        defaults={"key_jkt": kid, "endorser_jkt": device_keys.thumbprint(ks.public_jwk),
                  "sig": reg.b64u(p1363(ec_priv, msg)), "sig_alg": reg.ES256})[0]


def v3_statement(conn, *, agents=(), my_computers=(), endorsers=(), canopy_web=None, version=None) -> dict:
    st = {"account_id": conn.account_id, "agents": sorted(str(a.pk) for a in agents), "by_kid": KID["owner"],
          "connection": str(conn.pk), "endorsers": sorted(endorsers), "my_computers": sorted(my_computers),
          "sig_alg": reg.RSA_PSS_4096, "v": 3,
          "version": conn.statement_version + 1 if version is None else version}
    if canopy_web is not None:
        st["canopy_web"], st["canopy_web_signer"] = canopy_web
    return st


def seal_v3(conn, name: str, plain: str, rs) -> str:
    return zk_seal.seal_to_v3(plain, agent_id=conn.binding, name=name, kv=0, recipients=list(rs))


def member_sig(conn, value: str, name: str, expect: str, *, priv=OWNER, jwk=None) -> dict:
    return wire_v3.writer_sig(value, binding=conn.binding, name=name, expect=expect, by_kind="member",
                              by_target=str(conn.owner_user_id), public_jwk=jwk or JWK["owner"],
                              sign=rsa_signer(priv))


def v3_share(conn, user, *, agents=(), my_computers=(), endorsers=(), canopy_web=None, to=None, version=None,
             statement=None, access=False, sign_with=OWNER) -> dict:
    """The `sharing.share` keyword arguments the owner's browser sends for a v3 share: the RSA-signed
    statement, and the refresh envelope (and the access one, with `access`) as zks3 to the owner's
    RSA key and to `to` (default: every v3 recipient canopy-web lists for that statement), with the
    owner's v3 writer signature."""
    conn.refresh_from_db()
    st = statement or v3_statement(conn, agents=agents, my_computers=my_computers, endorsers=endorsers,
                                   canopy_web=canopy_web, version=version)
    if to is None:
        to = [r for r in rcpt.recipients_v3(conn, st) if r[0] == "device" and r[1] != st.get("canopy_web")]
        if st.get("canopy_web"):  # the switch the share turns on: canopy-web's recipient key
            to.append(("device", st["canopy_web"], JWK["canopy_web"], reg.RSA_OAEP_4096))
    everyone = [("member", str(user.pk), JWK["owner"], reg.RSA_OAEP_4096), *to]
    sealed = seal_v3(conn, "refresh", _refresh_plain(conn, statement_floor=st["version"]), everyone)
    out = {"statement": st, "sig": reg.b64u(sign_with.sign(wire_v3.statement_msg(st), PSS, hashes.SHA256())),
           "by_jkt": conn.owner_key, "sealed": sealed,
           "sealed_sig": member_sig(conn, sealed, "refresh", conn.sealed_digest), "expect": conn.sealed_digest}
    if access:
        value = seal_v3(conn, "access", access_plain(conn, st["version"]), everyone)
        out["access_sealed"] = value
        out["access_sig"] = member_sig(conn, value, "access", vault_engine.value_digest(conn.access_sealed))
    return out


def access_plain(conn, floor: int, token: str = "00D!v3-fresh") -> str:
    return json.dumps({"v": 1, "access_token": token, "expires_at": 1793501800, "instance_url": conn.instance_url,
                       "account_id": conn.account_id, "scope": "api", "owner_key": conn.owner_key,
                       "statement_floor": floor}, separators=(",", ":"))


def machine_sig(conn, value: str, name: str, expect: str, *, target=None, jwk=None, sign=None) -> dict:
    """A v3 writer signature by the RSA machine (default), or by whatever `target`/`jwk`/`sign` say."""
    return wire_v3.writer_sig(value, binding=conn.binding, name=name, expect=expect, by_kind="device",
                              by_target=target or KID["machine"], public_jwk=jwk or JWK["machine"],
                              sign=sign or rsa_signer(MACHINE))


def machine_write_v3(conn, lease_id, *, to=None, rotated=False, sig=None, value=None, **by) -> dict:
    """The write-back body the RSA machine sends for a v3 connection after refreshing."""
    conn.refresh_from_db()
    rs = rcpt.recipients_v3(conn) if to is None else to
    value = value or seal_v3(conn, "access", access_plain(conn, conn.statement_version), rs)
    body = {"lease_id": lease_id, "access_sealed": value,
            "access_sig": sig or machine_sig(conn, value, "access", vault_engine.value_digest(conn.access_sealed),
                                             **by),
            "access_expires_at": (timezone.now() + timedelta(minutes=30)).isoformat(),
            "expect": conn.sealed_digest, "rotated": rotated}
    if rotated:
        sealed = seal_v3(conn, "refresh", json.dumps({"refresh_token": "5Aep_rotated"}), rs)
        body["sealed"], body["sealed_sig"] = sealed, machine_sig(conn, sealed, "refresh", conn.sealed_digest, **by)
    return body


def open_as_owner(conn, value: str, name: str) -> dict:
    return json.loads(zk_seal.open_for(value, agent_id=conn.binding, name=name, kv=0, kind="member",
                                       target=str(conn.owner_user_id), decrypt=lambda wk: OWNER.decrypt(wk, OAEP),
                                       own_jwk=JWK["owner"]))
