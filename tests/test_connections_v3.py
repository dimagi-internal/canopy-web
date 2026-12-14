"""Connections v3: RSA-4096 envelopes, the RSA grant statement and writer signatures
(docs/vault/connections-v3/connections_v3_reference.py), and canopy-web's two KMS RSA keys
(`server_key_rsa`) through which it reads a v3 connection.

The vectors are checked byte for byte against the reference, then from the decrypt / verify side
through canopy-web's own code (RSA-OAEP and RSA-PSS are randomized: only the reference pins them).
KMS is a stub around the vectors' fixed RSA keys: nothing here generates an RSA key.
"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from django.utils import timezone

from apps.agents.credentials import vault_engine, zk_seal
from apps.agents.credentials.zk import ZkError
from apps.common import crypto_registry as reg
from apps.connections import recipients as rcpt
from apps.connections import server_key, server_key_rsa, server_tokens, sharing, wire_v3
from apps.connections.models import Connection
from apps.connections.wire import WireError
from apps.passkeys.models import UserVaultKeyset
from apps.system import crypto_coverage
from tests.fixtures.connection_calls import TokensWorld
from tests.fixtures.connections import (
    FAKE_REFRESH,
    REVOKE_URL,
    FakeSF,
    _refresh_plain,
    _resp,
    _token_body,
    sealed_to_owner,
)

DIR = Path(__file__).resolve().parent.parent / "docs" / "vault" / "connections-v3"
V = json.loads((DIR / "connections_v3_vectors.json").read_text())
K, E = V["keys"], V["envelope"]
OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32)


def _priv(name: str):
    return serialization.load_der_private_key(reg.unb64u(K[name]["pkcs8_b64u"]), None)


OWNER, MACHINE, CW, CW_SIGNER = (_priv(n) for n in ("owner", "machine", "canopy_web", "canopy_web_signer"))
JWK = {n: K[n]["public_jwk"] for n in ("owner", "machine", "canopy_web", "canopy_web_signer")}
KID = {n: K[n]["kid"] for n in JWK}
CONNECTION = V["statement"]["statement"]["connection"]
ACCOUNT = V["statement"]["statement"]["account_id"]


def _ref():
    spec = importlib.util.spec_from_file_location("connections_v3_reference", DIR / "connections_v3_reference.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _no_rsa_keys():
    server_key_rsa.use_software_keys_for_tests(None, None)
    server_tokens._forget_all()
    yield
    server_key_rsa.use_software_keys_for_tests(None, None)
    server_tokens._forget_all()


# ── the vectors ─────────────────────────────────────────────────────────────────────


def test_the_committed_vectors_are_what_the_reference_makes():
    assert _ref().vectors() == V


def test_the_vector_keys_are_the_keys_their_jwks_and_kids_name():
    for name, priv in (("owner", OWNER), ("machine", MACHINE), ("canopy_web", CW), ("canopy_web_signer", CW_SIGNER)):
        assert reg.kid(JWK[name]) == KID[name]
        assert priv.public_key().public_numbers().n == int.from_bytes(reg.unb64u(JWK[name]["n"]), "big")
        assert priv.key_size == 4096


def test_canopy_webs_entry_opens_through_the_registry_byte_for_byte():
    entry = next(e for e in zk_seal.sealed_entries(E["sealed"]) if e[1] == KID["canopy_web"])
    assert entry == ("device", KID["canopy_web"], reg.RSA_OAEP_4096)
    raw = next(r for r in wire_v3.sealed_entries(E["sealed"]) if r["target"] == KID["canopy_web"])
    assert CW.decrypt(reg.unb64u(raw["wk"]), OAEP).hex() == E["canopy_web_entry"]["oaep_secret_hex"]
    assert zk_seal.seal_info_v3(E["binding"], "refresh", 0, "device", KID["canopy_web"],
                                reg.RSA_OAEP_4096) == E["canopy_web_entry"]["info"]
    text = zk_seal.open_for(E["sealed"], agent_id=E["binding"], name="refresh", kv=0, kind="device",
                            target=KID["canopy_web"], decrypt=lambda wk: CW.decrypt(wk, OAEP), own_jwk=JWK["canopy_web"])
    assert text == E["plaintext"]
    zk_seal.check_sealed_value(E["sealed"], "sealed")  # a v3 envelope passes the gate every zks* write does
    for name, kv, own in (("access", 0, JWK["canopy_web"]), ("refresh", 1, JWK["canopy_web"]),
                          ("refresh", 0, JWK["canopy_web_signer"])):
        with pytest.raises(ZkError):
            zk_seal.open_for(E["sealed"], agent_id=E["binding"], name=name, kv=kv, kind="device",
                             target=KID["canopy_web"], decrypt=lambda wk: CW.decrypt(wk, OAEP), own_jwk=own)


def test_the_entries_and_their_digests_are_the_vectors():
    assert {(e["kind"], e["target"], e["digest"]) for e in wire_v3.signed_entries(E["sealed"])} == \
        {(e["kind"], e["target"], e["digest"]) for e in E["entries"]}
    assert wire_v3.envelope_msg(E["binding"], "refresh", E["device_writer"]["sig"]["by"], reg.RSA_PSS_4096,
                                E["device_writer"]["sig"]["expect"],
                                E["device_writer"]["sig"]["entries"]).decode() == E["device_writer"]["msg"]


@pytest.mark.parametrize("writer", ["device_writer", "member_writer", "canopy_web_writer"])
def test_each_writer_signature_verifies_for_every_recipient(writer):
    sig = E[writer]["sig"]
    assert wire_v3.check_writer_sig(E["sealed"], sig) == sig
    for e in E["entries"]:
        assert wire_v3.writer_verifies(E["sealed"], sig, binding=E["binding"], name="refresh", kind=e["kind"],
                                       target=e["target"])
    # keep_only drops recipients; every kept reader's check still holds.
    kept = E["kept_for_canopy_web_and_owner"]
    assert wire_v3.check_writer_sig(kept, sig) == sig
    assert wire_v3.writer_verifies(kept, sig, binding=E["binding"], name="refresh", kind="device",
                                   target=KID["canopy_web"])


@pytest.mark.parametrize("change", [
    lambda s: {**s, "expect": ""},
    lambda s: {**s, "by": {**s["by"], "target": "8" if s["by"]["kind"] == "member" else KID["owner"]}},
    lambda s: {**s, "by": {**s["by"], "public_jwk": JWK["machine"] if s["by"]["public_jwk"] != JWK["machine"]
                           else JWK["owner"]}},
    lambda s: {**s, "entries": [{**e, "digest": "0" * 64} for e in s["entries"]]},
])
def test_a_changed_writer_signature_does_not_verify(change):
    sig = change(copy.deepcopy(E["member_writer"]["sig"]))
    verified = wire_v3.writer_verifies(E["sealed"], sig, binding=E["binding"], name="refresh", kind="device",
                                       target=KID["canopy_web"])
    assert not verified


def test_a_writer_signature_is_bound_to_its_binding_and_name():
    sig = E["device_writer"]["sig"]
    assert not wire_v3.writer_verifies(E["sealed"], sig, binding="connection:x", name="refresh", kind="device",
                                       target=KID["canopy_web"])
    assert not wire_v3.writer_verifies(E["sealed"], sig, binding=E["binding"], name="access", kind="device",
                                       target=KID["canopy_web"])


@pytest.mark.parametrize("change, why", [
    (lambda s: {**s, "v": 1}, "exactly"),
    (lambda s: {**s, "sig_alg": "rsa-pss-2048"}, "unknown signature alg"),
    (lambda s: {**s, "sig_alg": reg.ES256}, "not a key that makes"),
    (lambda s: {**s, "by": {**s["by"], "kind": "agent"}}, "by.kind"),
    (lambda s: {**s, "entries": s["entries"][1:]}, "every recipient"),
    (lambda s: {**s, "entries": list(reversed(s["entries"]))}, "sorted"),
    (lambda s: {**s, "sig": s["sig"][:-4]}, "length"),
    (lambda s: {**s, "macs": []}, "exactly"),
])
def test_a_malformed_writer_signature_is_refused(change, why):
    with pytest.raises(WireError) as e:
        wire_v3.check_writer_sig(E["sealed"], change(copy.deepcopy(E["device_writer"]["sig"])))
    assert e.value.code == "bad_writer_sig" and why in e.value.detail


def test_a_v3_writer_signature_goes_only_with_a_zks3_envelope():
    with pytest.raises(WireError, match="zks3"):
        wire_v3.check_writer_sig("zks1:" + E["sealed"][5:], E["device_writer"]["sig"])


def test_a_writer_signature_canopy_web_makes_verifies():
    sig = wire_v3.writer_sig(E["sealed"], binding=E["binding"], name="refresh", expect="", by_kind="device",
                             by_target=KID["canopy_web"], public_jwk=JWK["canopy_web_signer"],
                             sign=lambda m: CW_SIGNER.sign(m, PSS, hashes.SHA256()))
    assert sig["sig_alg"] == reg.RSA_PSS_4096
    wire_v3.check_writer_sig(E["sealed"], sig)
    assert wire_v3.writer_verifies(E["sealed"], sig, binding=E["binding"], name="refresh", kind="member",
                                   target="7")


@pytest.mark.parametrize("which", ["statement", "statement_canopy_web"])
def test_the_statements_check_and_verify(which):
    st, sig = V[which]["statement"], V[which]["sig"]
    assert wire_v3.statement_msg(st).decode() == V[which]["msg"]
    assert wire_v3.check_statement(st, connection_id=CONNECTION, account_id=ACCOUNT) == st
    assert wire_v3.verify_statement(st, sig, JWK["owner"])
    assert not wire_v3.verify_statement(st, sig, JWK["machine"])
    for bad in ({**st, "version": st["version"] + 1}, {**st, "agents": ["12"]}, {**st, "by_kid": KID["machine"]},
                {**st, "v": 1}, {**st, "sig_alg": reg.ES256}):
        assert not wire_v3.verify_statement(bad, sig, JWK["owner"])
    assert not wire_v3.verify_statement(st, "junk", JWK["owner"])


@pytest.mark.parametrize("name", sorted(V["statement_canopy_web"]["must_fail"]))
def test_a_statement_that_names_canopy_web_badly_is_refused(name):
    with pytest.raises(WireError) as e:
        wire_v3.check_statement(V["statement_canopy_web"]["must_fail"][name], connection_id=CONNECTION,
                                account_id=ACCOUNT)
    assert e.value.code == "bad_statement"


@pytest.mark.parametrize("change", [
    lambda s: {**s, "v": 1}, lambda s: {**s, "sig_alg": reg.ES256}, lambda s: {**s, "by_kid": "x"},
    lambda s: {**s, "account_id": "other"}, lambda s: {**s, "connection": "00000000-0000-4000-8000-000000000000"},
    lambda s: {**s, "my_computers": list(reversed(s["my_computers"]))},
    lambda s: {k: v for k, v in s.items() if k != "sig_alg"}, lambda s: {**s, "extra": 1},
])
def test_a_malformed_statement_is_refused(change):
    with pytest.raises(WireError):
        wire_v3.check_statement(change(dict(V["statement"]["statement"])), connection_id=CONNECTION,
                                account_id=ACCOUNT)


# ── canopy-web's RSA keys in KMS ────────────────────────────────────────────────────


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
        from cryptography.hazmat.primitives.asymmetric import utils  # noqa: PLC0415 — only the stub prehashes

        return {"Signature": self.keys[KeyId][0].sign(Message, PSS, utils.Prehashed(hashes.SHA256()))}


@pytest.fixture
def kms(settings, monkeypatch):
    settings.CONNECTIONS_SERVER_RSA_KMS_KEY = "alias/r"
    settings.CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY = "alias/s"
    fake = FakeKms()
    monkeypatch.setattr(server_key, "_client", lambda: fake)
    server_key_rsa._reset()
    yield fake
    server_key_rsa._reset()


def test_unset_means_no_rsa_key_and_nothing_asked(settings, monkeypatch):
    settings.CONNECTIONS_SERVER_RSA_KMS_KEY = ""
    settings.CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY = ""
    monkeypatch.setattr(server_key, "_client", lambda: pytest.fail("KMS asked"))
    assert not server_key_rsa.available()
    assert server_key_rsa.cached_public_jwk() is None
    with pytest.raises(server_key.Unavailable):
        server_key_rsa.public_jwk()
    assert sharing.server_rsa_state() is None


def test_one_key_alone_is_not_enough(settings):
    settings.CONNECTIONS_SERVER_RSA_KMS_KEY = "alias/r"
    settings.CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY = ""
    assert not server_key_rsa.available()


def test_the_public_keys_come_from_kms_once_and_are_published(kms):
    assert server_key_rsa.available()
    assert server_key_rsa.cached_public_jwk() is None  # nothing read yet
    assert server_key_rsa.kid(server_key_rsa.RECIPIENT) == KID["canopy_web"]
    assert server_key_rsa.kid(server_key_rsa.SIGNER) == KID["canopy_web_signer"]
    server_key_rsa.public_jwk(server_key_rsa.RECIPIENT)
    assert [c for c in kms.calls if c[0] == "get_public_key"] == [("get_public_key", "alias/r"),
                                                                  ("get_public_key", "alias/s")]
    assert server_key_rsa.cached_public_jwk() == JWK["canopy_web"]
    assert sharing.server_rsa_state() == {"kid": KID["canopy_web"], "public_jwk": JWK["canopy_web"],
                                          "signer_kid": KID["canopy_web_signer"],
                                          "signer_public_jwk": JWK["canopy_web_signer"]}


def test_a_key_of_the_wrong_spec_is_refused_and_not_asked_again_at_once(settings, monkeypatch):
    settings.CONNECTIONS_SERVER_RSA_KMS_KEY = "alias/r"
    settings.CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY = "alias/s"
    fake = FakeKms(spec="RSA_2048")
    monkeypatch.setattr(server_key, "_client", lambda: fake)
    server_key_rsa._reset()
    with pytest.raises(server_key.Unavailable, match="RSA_4096"):
        server_key_rsa.public_jwk()
    with pytest.raises(server_key.Unavailable, match="could not be read"):
        server_key_rsa.public_jwk()
    assert len(fake.calls) == 1
    assert sharing.server_rsa_state() is None


def test_a_kms_failure_is_a_fixed_unavailable(settings, monkeypatch):
    settings.CONNECTIONS_SERVER_RSA_KMS_KEY = "alias/r"
    settings.CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY = "alias/s"
    monkeypatch.setattr(server_key, "_client", lambda: FakeKms(fail=True))
    server_key_rsa._reset()
    with pytest.raises(server_key.Unavailable, match="could not be read"):
        server_key_rsa.public_jwk()


def test_kms_decrypt_opens_canopy_webs_v3_entry(kms):
    ops = server_key_rsa.key_ops()
    text = zk_seal.open_for(E["sealed"], agent_id=E["binding"], name="refresh", kv=0, kind="device",
                            target=KID["canopy_web"], decrypt=ops.decrypt, own_jwk=ops.jwk)
    assert text == E["plaintext"]
    assert ("decrypt", "alias/r", "RSAES_OAEP_SHA_256") in kms.calls


def test_kms_sign_makes_a_writer_signature_any_reader_verifies(kms):
    sig = wire_v3.writer_sig(E["sealed"], binding=E["binding"], name="refresh", expect="", by_kind="device",
                             by_target=server_key_rsa.kid(), public_jwk=server_key_rsa.public_jwk(server_key_rsa.SIGNER),
                             sign=server_key_rsa.sign)
    assert ("sign", "alias/s", "DIGEST", "RSASSA_PSS_SHA_256") in kms.calls
    assert wire_v3.writer_verifies(E["sealed"], sig, binding=E["binding"], name="refresh", kind="member", target="7")


# ── canopy-web reading a v3 connection ─────────────────────────────────────────────


ACCESS = "00D!v3-access"


def _seal(conn, name: str, plain: dict, recipients) -> str:
    return zk_seal.seal_to_v3(json.dumps(plain, separators=(",", ":")), agent_id=conn.binding, name=name, kv=0,
                              recipients=recipients)


def _member_sig(conn, value: str, name: str, *, priv=OWNER, jwk=None) -> dict:
    return wire_v3.writer_sig(value, binding=conn.binding, name=name, expect="", by_kind="member",
                              by_target=str(conn.owner_user_id), public_jwk=jwk or JWK["owner"],
                              sign=lambda m: priv.sign(m, PSS, hashes.SHA256()))


@pytest.fixture
def v3(db):
    """A connection its owner re-shared as v3: the owner's keyset has the vectors' RSA key, the v3
    statement names canopy-web's two keys, and both envelopes are zks3 to canopy-web and the owner,
    signed by the owner."""
    server_key_rsa.use_software_keys_for_tests(recipient=CW, signer=CW_SIGNER)
    world = TokensWorld()
    conn = sealed_to_owner({"agent": world.eva}, world.person, app=world.app, server_use=True)
    UserVaultKeyset.objects.filter(user=world.person).update(rsa_public_jwk=JWK["owner"], rsa_kid=KID["owner"])
    version = 4
    statement = {"account_id": conn.account_id, "agents": [str(world.eva.pk)], "by_kid": KID["owner"],
                 "canopy_web": KID["canopy_web"], "canopy_web_signer": KID["canopy_web_signer"],
                 "connection": str(conn.pk), "endorsers": [], "my_computers": [], "sig_alg": reg.RSA_PSS_4096,
                 "v": 3, "version": version}
    wire_v3.check_statement(statement, connection_id=conn.pk, account_id=conn.account_id)
    sig = reg.b64u(OWNER.sign(wire_v3.statement_msg(statement), PSS, hashes.SHA256()))
    assert wire_v3.verify_statement(statement, sig, JWK["owner"])
    rs = [("device", KID["canopy_web"], JWK["canopy_web"], reg.RSA_OAEP_4096),
          ("member", str(conn.owner_user_id), JWK["owner"], reg.RSA_OAEP_4096)]
    refresh = {**json.loads(_refresh_plain(conn)), "statement_floor": version}
    access = {"v": 1, "access_token": ACCESS, "expires_at": int(time.time()) + 1800, "instance_url": conn.instance_url,
              "account_id": conn.account_id, "scope": "api", "owner_key": conn.owner_key, "statement_floor": version}
    conn.sealed = _seal(conn, "refresh", refresh, rs)
    conn.sealed_sig = _member_sig(conn, conn.sealed, "refresh")
    conn.sealed_digest = vault_engine.value_digest(conn.sealed)
    conn.access_sealed = _seal(conn, "access", access, rs)
    conn.access_sig = _member_sig(conn, conn.access_sealed, "access")
    conn.access_expires_at = timezone.now() + timedelta(seconds=1800)
    conn.statement, conn.statement_sig, conn.statement_version = statement, "", version
    conn.state = Connection.ACTIVE
    conn.save()
    return SimpleNamespace(world=world, conn=conn, rs=rs, access=access)


def test_canopy_web_reads_a_v3_access_token_through_its_rsa_key(v3):
    token, instance = server_tokens.access_token(v3.conn)
    assert (token, instance) == (ACCESS, v3.conn.instance_url)


def test_a_v3_connection_is_off_while_the_rsa_keys_are_unset(v3):
    server_key_rsa.use_software_keys_for_tests(None, None)
    with pytest.raises(server_tokens.ServerUseOff) as e:
        server_tokens.access_token(v3.conn)
    assert e.value.why == "no_key"


def test_a_v3_statement_naming_another_signer_does_not_reach_canopy_web(v3):
    Connection.objects.filter(pk=v3.conn.pk).update(statement={**v3.conn.statement, "canopy_web_signer": KID["machine"]})
    with pytest.raises(server_tokens.ServerUseOff) as e:
        server_tokens.access_token(v3.conn)
    assert e.value.why == "not_sealed"


def test_a_v3_envelope_signed_by_a_key_the_statement_does_not_allow_is_refused(v3):
    forged = _member_sig(v3.conn, v3.conn.access_sealed, "access", priv=MACHINE, jwk=JWK["machine"])
    Connection.objects.filter(pk=v3.conn.pk).update(access_sig=forged)
    with pytest.raises(server_tokens.Refused):
        server_tokens.access_token(v3.conn)


def test_a_v3_envelope_whose_signature_does_not_verify_is_refused(v3):
    other = _seal(v3.conn, "access", {**v3.access, "access_token": "00D!swapped"}, v3.rs)
    Connection.objects.filter(pk=v3.conn.pk).update(access_sealed=other)  # the old signature beside new bytes
    with pytest.raises(server_tokens.Refused):
        server_tokens.access_token(v3.conn)


def test_a_v3_envelope_with_a_v1_writer_is_refused(v3):
    Connection.objects.filter(pk=v3.conn.pk).update(access_sig={"by": {}, "expect": "", "macs": []})
    with pytest.raises(server_tokens.Refused):
        server_tokens.access_token(v3.conn)


def test_a_machine_in_the_v3_statement_may_write_and_a_stranger_may_not(v3):
    by = {"kind": "device", "target": KID["machine"], "public_jwk": JWK["machine"]}
    assert not rcpt.writer_provable_v3(v3.conn, by)
    v3.conn.statement = {**v3.conn.statement, "my_computers": [KID["machine"]]}
    assert rcpt.writer_provable_v3(v3.conn, by)
    assert not rcpt.writer_provable_v3(v3.conn, {**by, "target": KID["owner"]})  # a key not its own
    cw = {"kind": "device", "target": KID["canopy_web"], "public_jwk": JWK["canopy_web_signer"]}
    assert rcpt.writer_provable_v3(v3.conn, cw, server_kid=KID["canopy_web"], server_signer_kid=KID["canopy_web_signer"])
    assert not rcpt.writer_provable_v3(v3.conn, cw, server_kid=KID["canopy_web"], server_signer_kid=KID["machine"])


# ── canopy-web refreshing a v3 connection ──────────────────────────────────────────


def _never_sleep(_seconds):
    raise AssertionError("did not expect to wait")


def _refresh(v3, *, rotated: bool = False) -> Connection:
    """Expire the stored access token and let canopy-web refresh it at a fake Salesforce."""
    Connection.objects.filter(pk=v3.conn.pk).update(access_expires_at=timezone.now() + timedelta(seconds=10))
    body = _token_body(access_token="00D!new", refresh_token="5Aep_rotated" if rotated else None)
    with FakeSF(token=[_resp(body=body)]) as sf:
        assert server_tokens.access_token(v3.conn, sleep=_never_sleep) == ("00D!new", v3.conn.instance_url)
    assert len(sf.token_calls()) == 1 and sf.token_calls()[0][2]["refresh_token"] == FAKE_REFRESH
    return Connection.objects.get(pk=v3.conn.pk)


def _signed_by_canopy_web(row: Connection, value: str, sig: dict, name: str, expect: str) -> None:
    assert sig["v"] == 3 and sig["sig_alg"] == reg.RSA_PSS_4096 and sig["expect"] == expect
    assert sig["by"] == {"kind": "device", "target": KID["canopy_web"], "public_jwk": JWK["canopy_web_signer"]}
    assert wire_v3.check_writer_sig(value, sig) == sig
    for kind, target in zk_seal.sealed_targets(value):  # every reader can check its own entry
        assert wire_v3.writer_verifies(value, sig, binding=row.binding, name=name, kind=kind, target=target)
    assert rcpt.writer_provable_v3(row, sig["by"], server_kid=KID["canopy_web"],
                                   server_signer_kid=KID["canopy_web_signer"])


def _owner_opens(row: Connection, value: str, name: str) -> dict:
    return json.loads(zk_seal.open_for(value, agent_id=row.binding, name=name, kv=0, kind="member",
                                       target=str(row.owner_user_id), decrypt=lambda wk: OWNER.decrypt(wk, OAEP),
                                       own_jwk=JWK["owner"]))


def test_canopy_web_refreshes_a_v3_connection_sealing_zks3_and_signing_with_its_signing_key(v3):
    sealed, digest = v3.conn.sealed, v3.conn.sealed_digest
    old_access = v3.conn.access_sealed
    row = _refresh(v3)
    assert row.access_sealed.startswith(zk_seal.SEALED_V3_PREFIX)
    assert {(e["kind"], e["target"], e["alg"]) for e in wire_v3.sealed_entries(row.access_sealed)} == {
        ("device", KID["canopy_web"], reg.RSA_OAEP_4096), ("member", str(row.owner_user_id), reg.RSA_OAEP_4096)}
    _signed_by_canopy_web(row, row.access_sealed, row.access_sig, "access", vault_engine.value_digest(old_access))
    plain = _owner_opens(row, row.access_sealed, "access")
    assert plain["access_token"] == "00D!new" and plain["statement_floor"] == 4 and plain["owner_key"] == row.owner_key
    assert (row.sealed, row.sealed_digest) == (sealed, digest)  # nothing rotated: the refresh envelope stays
    assert row.lease_id is None and row.lease_holder == ""
    # What it wrote, canopy-web reads back (from the cache first, then from the row).
    server_tokens._forget_all()
    with FakeSF() as sf:
        assert server_tokens.access_token(row)[0] == "00D!new"
    assert sf.calls == []


def test_a_rotated_refresh_token_reseals_the_v3_refresh_envelope(v3):
    before = _owner_opens(v3.conn, v3.conn.sealed, "refresh")
    old = v3.conn.sealed_digest
    row = _refresh(v3, rotated=True)
    assert row.sealed.startswith(zk_seal.SEALED_V3_PREFIX) and row.sealed_digest != old
    assert row.sealed_digest == vault_engine.value_digest(row.sealed)
    _signed_by_canopy_web(row, row.sealed, row.sealed_sig, "refresh", old)
    after = _owner_opens(row, row.sealed, "refresh")
    assert after == {**before, "refresh_token": "5Aep_rotated"}
    assert zk_seal.sealed_targets(row.sealed) == {("device", KID["canopy_web"]), ("member", str(row.owner_user_id))}


def test_canopy_web_seals_a_v3_refresh_to_each_machine_by_its_rsa_key(v3):
    """eva-cloud has an approved RSA key, endorsed v3 by the owner: canopy-web's write reaches it too."""
    from tests.fixtures.connections_v3 import endorse_v3, give_machine_rsa  # noqa: PLC0415 — this test only

    box = v3.world.eva_box
    give_machine_rsa(box)
    endorse_v3(v3.world.eva, box, v3.world.person, v3.world.person_priv)
    row = _refresh(v3, rotated=True)
    entries = {(e["kind"], e["target"]): e["alg"] for e in wire_v3.sealed_entries(row.access_sealed)}
    assert entries[("device", KID["machine"])] == reg.RSA_OAEP_4096
    assert zk_seal.sealed_targets(row.sealed) == set(entries)
    text = zk_seal.open_for(row.sealed, agent_id=row.binding, name="refresh", kv=0, kind="device",
                            target=KID["machine"], decrypt=lambda wk: MACHINE.decrypt(wk, OAEP), own_jwk=JWK["machine"])
    assert json.loads(text)["refresh_token"] == "5Aep_rotated"
    _signed_by_canopy_web(row, row.sealed, row.sealed_sig, "refresh", v3.conn.sealed_digest)


def test_canopy_webs_v3_refresh_goes_through_kms_decrypt_and_sign(v3, kms):
    server_key_rsa.use_software_keys_for_tests(None, None)  # the KMS stub, not the software keys
    row = _refresh(v3, rotated=True)
    assert ("decrypt", "alias/r", "RSAES_OAEP_SHA_256") in kms.calls
    signs = [c for c in kms.calls if c[0] == "sign"]
    assert signs == [("sign", "alias/s", "DIGEST", "RSASSA_PSS_SHA_256")] * 2  # access, then refresh
    _signed_by_canopy_web(row, row.access_sealed, row.access_sig, "access",
                          vault_engine.value_digest(v3.conn.access_sealed))
    _signed_by_canopy_web(row, row.sealed, row.sealed_sig, "refresh", v3.conn.sealed_digest)


def test_a_v3_refresh_that_cannot_sign_never_reaches_the_provider(v3, kms):
    server_key_rsa.use_software_keys_for_tests(None, None)
    server_key_rsa.public_jwk(server_key_rsa.RECIPIENT)
    kms.keys["alias/s"] = (CW_SIGNER, "ENCRYPT_DECRYPT")  # the signing key is not a SIGN_VERIFY key
    Connection.objects.filter(pk=v3.conn.pk).update(access_expires_at=timezone.now() + timedelta(seconds=10))
    with FakeSF() as sf, pytest.raises(server_key.Unavailable):
        server_tokens.access_token(v3.conn, sleep=_never_sleep)
    assert sf.token_calls() == []
    assert Connection.objects.get(pk=v3.conn.pk).lease_id is None


def test_canopy_web_may_revoke_a_v3_connection_sealed_to_its_rsa_key(v3):
    Connection.objects.filter(pk=v3.conn.pk).update(state=Connection.REVOKING)
    row = Connection.objects.get(pk=v3.conn.pk)
    assert server_tokens.may_revoke(row)
    with FakeSF() as sf:
        assert server_tokens.try_revoke(row) == server_tokens.REVOKED
    revokes = [c for c in sf.calls if c[1] == REVOKE_URL]
    assert len(revokes) == 1 and revokes[0][2]["token"] == FAKE_REFRESH
    assert not Connection.objects.filter(pk=v3.conn.pk).exists()


def test_canopy_web_cannot_revoke_a_v3_connection_without_its_rsa_keys(v3):
    Connection.objects.filter(pk=v3.conn.pk).update(state=Connection.REVOKING)
    row = Connection.objects.get(pk=v3.conn.pk)
    server_key_rsa.use_software_keys_for_tests(None, None)
    assert not server_tokens.may_revoke(row)
    with FakeSF() as sf:
        assert server_tokens.try_revoke(row) is None
    assert sf.calls == [] and Connection.objects.get(pk=v3.conn.pk).state == Connection.REVOKING


def test_a_v3_row_not_sealed_to_canopy_web_is_not_canopy_webs_to_revoke(v3):
    kept = zk_seal.keep_only(v3.conn.sealed, {("member", str(v3.conn.owner_user_id))})[0]
    Connection.objects.filter(pk=v3.conn.pk).update(state=Connection.REVOKING, sealed=kept)
    row = Connection.objects.get(pk=v3.conn.pk)
    assert not server_tokens.may_revoke(row)
    with FakeSF() as sf:
        assert server_tokens.try_revoke(row) is None
    assert sf.calls == []


def test_the_coverage_report_counts_connections_by_version(v3):
    out = crypto_coverage.report()["connections"]
    assert out["envelopes"]["v3"] == 2
    assert out["entries"]["v3"] == {reg.RSA_OAEP_4096: 4}
    assert out["statements"]["v3"] == 1
    assert out["writers"][reg.RSA_PSS_4096] == 2
    assert hashlib.sha256(v3.conn.sealed.encode()).hexdigest() == v3.conn.sealed_digest
