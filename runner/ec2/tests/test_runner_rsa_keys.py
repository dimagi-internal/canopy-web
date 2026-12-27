"""A cloud runner's RSA-4096 key in KMS (crypto agility, docs/architecture/vault-crypto.md § A
machine's keys; operator steps: docs/runbooks/runner-rsa-keys.md).

Pinned here, against stand-ins for KMS (nothing leaves the machine):

* the broker's `rsa_public_key` / `decrypt` ops — exactly the request and answer fields
  the canopy CLI's broker client sends and reads (`orchestrator.device_key._broker_rsa_key`):
  `{"op": "rsa_public_key"}` → `{"jwk"}`, `{"op": "decrypt", "ciphertext_b64"}` →
  `{"plaintext_b64"}`, an error otherwise; a runner's RSA key only, from runners.json's
  `rsa_kms_key`; a runner without one gets the clear "no RSA key" answer and no KMS call;
* the RSA SubjectPublicKeyInfo → JWK parse, which the broker and cloud_runner each carry
  (both stdlib-only), agreeing with `cryptography`;
* `--setup-runners` naming each runner's RSA alias beside its ECDH one;
* a single box registering the KMS RSA key the canopy CLI pinned (`kms-rsa.json`) on
  `POST /api/runner-device-keys/`, and exactly as before when there is none;
* the `-ecdh` stack making an RSA_4096 key beside each ECDH key, decrypt for the runner's
  role only, retained.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import pathlib

import pytest

EC2 = pathlib.Path(__file__).resolve().parent.parent

ROLE = "arn:aws:iam::123456789012:role/RunnerRole-ABC"
CREDS = {"access_key": "ASIAEXAMPLE", "secret_key": "secret", "token": "tok", "expires_at": 0}
ECDH_JWK = {"kty": "EC", "crv": "P-256", "x": "a_hdX-hFmLEMphmewJzNfTXc1xlf3R3Hc3oMZwBu8lE",
            "y": "uVLyXuwd7tH8oZGDiZBGY1fTFK37fpdguNmvyPOala0"}


@pytest.fixture
def kb():
    spec = importlib.util.spec_from_file_location("kms_broker_rsa", EC2 / "kms_broker.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


@pytest.fixture(scope="module")
def rsa_key():
    """ONE RSA-4096 key for the whole file: generating one takes a second or more."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=4096)


def _spki(key) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return key.public_key().public_bytes(serialization.Encoding.DER,
                                         serialization.PublicFormat.SubjectPublicKeyInfo)


def _jwk(key) -> dict:
    nums = key.public_key().public_numbers()
    b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    return {"kty": "RSA", "n": b64u(nums.n.to_bytes(512, "big")), "e": b64u(nums.e.to_bytes(3, "big"))}


def _oaep():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    return padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


class KmsStandIn:
    """KMS's JSON API for one RSA_4096 key and one P-256 key, by key id: what `Kms.call` sends."""

    def __init__(self, rsa_key, *, rsa_ids=("alias/canopy-runner-rsa/role",), spec="RSA_4096",
                 usage="ENCRYPT_DECRYPT"):
        self.rsa_key, self.rsa_ids, self.spec, self.usage = rsa_key, set(rsa_ids), spec, usage
        self.calls: list[tuple[str, dict]] = []

    def call(self, op, body):
        self.calls.append((op, body))
        key_id = body.get("KeyId")
        if key_id not in self.rsa_ids:
            raise RuntimeError(f"KMS {op} answered 400 NotFoundException")
        if op == "GetPublicKey":
            return {"KeyId": f"arn:aws:kms:us-east-1:1:key/{key_id}", "KeySpec": self.spec,
                    "KeyUsage": self.usage, "EncryptionAlgorithms": ["RSAES_OAEP_SHA_1", "RSAES_OAEP_SHA_256"],
                    "PublicKey": base64.b64encode(_spki(self.rsa_key)).decode()}
        if op == "Decrypt":
            assert body["EncryptionAlgorithm"] == "RSAES_OAEP_SHA_256"
            plain = self.rsa_key.decrypt(base64.b64decode(body["CiphertextBlob"]), _oaep())
            return {"KeyId": key_id, "Plaintext": base64.b64encode(plain).decode(),
                    "EncryptionAlgorithm": "RSAES_OAEP_SHA_256"}
        raise AssertionError(op)


def _kms(kb, stand_in):
    kms = kb.Kms(creds=None)
    kms.call = stand_in.call  # the SigV4 + HTTP half is pinned by test_kms_broker.py
    return kms


ECDH_KEYS = {2001: "alias/canopy-runner-ecdh/role", 2002: "alias/canopy-runner-ecdh/role/agent-eva"}
RSA_KEYS = {2001: "alias/canopy-runner-rsa/role", 2002: "alias/canopy-runner-rsa/role/agent-eva"}


# ── the broker's RSA ops ─────────────────────────────────────────────────────────────────

def test_rsa_public_key_is_the_runners_own_rsa_4096_jwk(kb, rsa_key):
    stand_in = KmsStandIn(rsa_key)
    out = kb.answer(b'{"op":"rsa_public_key"}', 2001, ECDH_KEYS, _kms(kb, stand_in), rsa_keys=RSA_KEYS)
    assert out == {"jwk": _jwk(rsa_key)}
    assert [(op, b["KeyId"]) for op, b in stand_in.calls] == [("GetPublicKey", "alias/canopy-runner-rsa/role")]


def test_decrypt_opens_one_oaep_sha256_block_with_the_runners_key(kb, rsa_key):
    secret = bytes(range(32))
    wk = rsa_key.public_key().encrypt(secret, _oaep())
    stand_in = KmsStandIn(rsa_key)
    kms = _kms(kb, stand_in)
    out = kb.answer(json.dumps({"op": "decrypt", "ciphertext_b64": base64.b64encode(wk).decode()}).encode(),
                    2001, ECDH_KEYS, kms, rsa_keys=RSA_KEYS)
    assert base64.b64decode(out["plaintext_b64"]) == secret
    assert [op for op, _ in stand_in.calls] == ["GetPublicKey", "Decrypt"]
    # url-safe, unpadded base64 is read too (the CLI's own reader takes either).
    out = kb.answer(json.dumps({"op": "decrypt", "ciphertext_b64": base64.urlsafe_b64encode(wk).decode()
                                .rstrip("=")}).encode(), 2001, ECDH_KEYS, kms, rsa_keys=RSA_KEYS)
    assert base64.b64decode(out["plaintext_b64"]) == secret


def test_another_runners_rsa_key_is_never_used(kb, rsa_key):
    """uid 2002 asks: only ITS alias is ever sent to KMS, whatever the request says."""
    stand_in = KmsStandIn(rsa_key, rsa_ids={"alias/canopy-runner-rsa/role/agent-eva"})
    req = {"op": "rsa_public_key", "key_id": "alias/canopy-runner-rsa/role", "KeyId": "alias/x"}
    out = kb.answer(json.dumps(req).encode(), 2002, ECDH_KEYS, _kms(kb, stand_in), rsa_keys=RSA_KEYS)
    assert "jwk" in out
    assert {b["KeyId"] for _, b in stand_in.calls} == {"alias/canopy-runner-rsa/role/agent-eva"}


def test_a_runner_without_an_rsa_key_gets_a_clear_error_and_no_kms_call(kb, rsa_key):
    stand_in = KmsStandIn(rsa_key)
    kms = _kms(kb, stand_in)
    for line in (b'{"op":"rsa_public_key"}', json.dumps({"op": "decrypt", "ciphertext_b64": "AA"}).encode()):
        for rsa_keys in (None, {}, {2002: RSA_KEYS[2002]}):
            out = kb.answer(line, 2001, ECDH_KEYS, kms, rsa_keys=rsa_keys)
            assert out == {"error": kb.NO_RSA_KEY} and "no RSA key" in out["error"]
    assert stand_in.calls == []
    # …and the ECDH ops are exactly as before.
    assert "error" in kb.answer(b'{"op":"nope"}', 2001, ECDH_KEYS, kms, rsa_keys=RSA_KEYS)


def test_an_alias_the_stack_has_not_made_is_no_rsa_key_and_asked_once(kb, rsa_key):
    """runners.json names the alias before the stack is updated: KMS says NotFound, the runner
    hears "no RSA key", and the broker does not ask KMS again on every keeper pass."""
    stand_in = KmsStandIn(rsa_key, rsa_ids=())
    kms = _kms(kb, stand_in)
    for _ in range(3):
        assert kb.answer(b'{"op":"rsa_public_key"}', 2001, ECDH_KEYS, kms, rsa_keys=RSA_KEYS) == \
            {"error": kb.NO_RSA_KEY}
    assert len(stand_in.calls) == 1


def test_the_uid_gate_comes_first(kb, rsa_key):
    stand_in = KmsStandIn(rsa_key)
    out = kb.answer(b'{"op":"rsa_public_key"}', 4242, ECDH_KEYS, _kms(kb, stand_in), rsa_keys={4242: "alias/x"})
    assert "is not a runner on this machine" in out["error"] and stand_in.calls == []


@pytest.mark.parametrize("ciphertext_b64,why", [
    (None, "ciphertext_b64 must be"),
    ("", "ciphertext_b64 must be"),
    (123, "ciphertext_b64 must be"),
    ("!!!not base64!!!", "not base64"),
    (base64.b64encode(b"x" * 256).decode(), "not one 512-byte"),
    ("A" * 5000, "ciphertext_b64 must be"),
])
def test_decrypt_takes_exactly_one_rsa_4096_block(kb, rsa_key, ciphertext_b64, why):
    stand_in = KmsStandIn(rsa_key)
    out = kb.answer(json.dumps({"op": "decrypt", "ciphertext_b64": ciphertext_b64}).encode(), 2001, ECDH_KEYS,
                    _kms(kb, stand_in), rsa_keys=RSA_KEYS)
    assert why in out["error"]
    assert not [op for op, _ in stand_in.calls if op == "Decrypt"]


def test_decrypt_answers_only_a_32_byte_secret(kb, rsa_key):
    """The broker is no general decryption oracle: what an rsa-oaep-4096 wrap holds, or nothing."""
    wk = rsa_key.public_key().encrypt(b"a longer message than a key: 48 bytes long!!!!!", _oaep())
    out = kb.answer(json.dumps({"op": "decrypt", "ciphertext_b64": base64.b64encode(wk).decode()}).encode(),
                    2001, ECDH_KEYS, _kms(kb, KmsStandIn(rsa_key)), rsa_keys=RSA_KEYS)
    assert out == {"error": "the block did not open to a 32-byte secret"}


@pytest.mark.parametrize("spec,usage", [("RSA_2048", "ENCRYPT_DECRYPT"), ("RSA_4096", "SIGN_VERIFY"),
                                        ("ECC_NIST_P256", "KEY_AGREEMENT")])
def test_a_key_of_another_kind_is_refused_before_any_decrypt(kb, rsa_key, spec, usage):
    stand_in = KmsStandIn(rsa_key, spec=spec, usage=usage)
    wk = rsa_key.public_key().encrypt(b"s" * 32, _oaep())
    out = kb.answer(json.dumps({"op": "decrypt", "ciphertext_b64": base64.b64encode(wk).decode()}).encode(),
                    2001, ECDH_KEYS, _kms(kb, stand_in), rsa_keys=RSA_KEYS)
    assert "not an RSA-4096 encrypt/decrypt key" in out["error"]
    assert [op for op, _ in stand_in.calls] == ["GetPublicKey"]


def test_runners_json_maps_uids_to_rsa_keys(kb, tmp_path):
    (tmp_path / "runners.json").write_text(json.dumps({"runners": [
        {"id": "dimagi", "uid": 2001, "kms_key": ECDH_KEYS[2001], "rsa_kms_key": RSA_KEYS[2001]},
        {"id": "agent-eva", "uid": 2002, "kms_key": ECDH_KEYS[2002], "rsa_kms_key": RSA_KEYS[2002]},
        {"id": "older", "uid": 2003, "kms_key": "alias/canopy-runner-ecdh/role/older"},   # written before RSA
        {"id": "root", "uid": 0, "kms_key": "k", "rsa_kms_key": "r"},
    ]}))
    path = str(tmp_path / "runners.json")
    assert kb.load_rsa_keys(path) == RSA_KEYS
    assert kb.load_keys(path) == {**ECDH_KEYS, 2003: "alias/canopy-runner-ecdh/role/older"}


def test_the_rsa_ops_over_a_real_socket(kb, rsa_key, tmp_path):
    import socket
    import tempfile
    import threading

    path = tempfile.mktemp(prefix="kmsb-rsa-", suffix=".sock", dir="/tmp")
    server = kb.Broker(path, _kms(kb, KmsStandIn(rsa_key)), keys_loader=lambda: ECDH_KEYS,
                       uid_of=lambda sock: 2001, rsa_keys_loader=lambda: RSA_KEYS)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(path)
        s.sendall(b'{"op":"rsa_public_key"}\n')
        buf = b""
        while b"\n" not in buf:
            buf += s.recv(65536)
        s.close()
        assert json.loads(buf) == {"jwk": _jwk(rsa_key)}
    finally:
        server.shutdown()
        server.server_close()


# ── the SPKI parse both stdlib files carry ───────────────────────────────────────────────

def test_both_parses_agree_with_cryptography(kb, cloud_runner, rsa_key):
    der = _spki(rsa_key)
    assert kb.rsa_spki_to_jwk(der) == cloud_runner.rsa_spki_to_jwk(der) == _jwk(rsa_key)
    assert _jwk(rsa_key)["e"] == "AQAB"


def test_both_parses_refuse_what_is_not_rsa_4096(kb, cloud_runner):
    from cryptography.hazmat.primitives.asymmetric import ec, rsa

    small = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    p256 = ec.generate_private_key(ec.SECP256R1())
    for der in (_spki(small), _spki(p256), b"", b"\x30\x03\x02\x01\x01", _spki(small) + b"\x00"):
        for parse in (kb.rsa_spki_to_jwk, cloud_runner.rsa_spki_to_jwk):
            with pytest.raises(ValueError):
                parse(der)


def test_rsa_kid_is_the_rfc7638_thumbprint_canopy_web_registers(cloud_runner, rsa_key):
    from apps.common import crypto_registry

    jwk = _jwk(rsa_key)
    assert cloud_runner.rsa_kid(jwk) == crypto_registry.kid(jwk)


# ── runners.json ─────────────────────────────────────────────────────────────────────────

def test_each_runner_has_an_rsa_alias_named_like_its_ecdh_one(cloud_runner):
    runners = cloud_runner.parse_runners("tree:dimagi,agent:eva", workspace="dimagi", box="cloud-ec2-2")
    role = "RunnerRole-ABC"
    assert cloud_runner.runner_rsa_kms_key(runners[0], "cloud-ec2-2", role) == f"alias/canopy-runner-rsa/{role}"
    assert cloud_runner.runner_rsa_kms_key(runners[1], "cloud-ec2-2", role) == \
        f"alias/canopy-runner-rsa/{role}/agent-eva"
    # The ECDH aliases are unchanged.
    assert cloud_runner.runner_kms_key(runners[1], "cloud-ec2-2", role) == f"alias/canopy-runner-ecdh/{role}/agent-eva"


# ── a single box's enrollment ────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _box(monkeypatch, tmp_path):
    monkeypatch.delenv("CANOPY_DEVICE_KEY", raising=False)              # conftest turns it off
    monkeypatch.setenv("CANOPY_AWS_IMDS_URL", "http://127.0.0.1:9")   # closed: refuses at once
    monkeypatch.setenv("CANOPY_DEVICE_KEY_DIR", str(tmp_path / "dk"))


def _enroll(cloud_runner, monkeypatch, *, ecdh_kind="aws-kms", reply_rsa_kid=None):
    monkeypatch.setattr(cloud_runner, "_aws_instance_credentials", lambda: CREDS)
    monkeypatch.setattr(cloud_runner, "_aws_role_arn", lambda creds: ROLE)
    logs: list[str] = []
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: logs.append(m))
    monkeypatch.setattr(cloud_runner, "_ecdh_public_key", lambda: {"jwk": ECDH_JWK, "jkt": "K", "kind": ecdh_kind})
    posts = []

    def api(method, path, body=None, *, prefix="/api/harness", headers=None):
        posts.append(body)
        reply = {"id": "k1", "jkt": "f" * 64, "status": "active", "approve_url": "u", "ecdh_jkt": "K"}
        if reply_rsa_kid is not None:
            reply["rsa_kid"] = reply_rsa_kid(body)
        return 200, reply

    monkeypatch.setattr(cloud_runner, "_api", api)
    st = cloud_runner.enroll_aws_device_key("r-ec2")
    return st, posts, logs


def _marker(tmp_path, key) -> None:
    d = tmp_path / "dk"
    d.mkdir(parents=True, exist_ok=True)
    (d / "kms-rsa.json").write_text(json.dumps({
        "provider": "aws-kms", "key_arn": "arn:aws:kms:us-east-1:1:key/abc", "region": "us-east-1",
        "public_der": base64.b64encode(_spki(key)).decode()}))


def test_a_box_registers_the_kms_rsa_key_the_cli_pinned(cloud_runner, monkeypatch, tmp_path, rsa_key):
    _marker(tmp_path, rsa_key)
    kid = cloud_runner.rsa_kid(_jwk(rsa_key))
    st, (body,), _ = _enroll(cloud_runner, monkeypatch, reply_rsa_kid=lambda b: kid)
    assert body["rsa_public_jwk"] == _jwk(rsa_key) and body["rsa_store"] == "aws-kms"
    assert body["ecdh_public_jwk"] == ECDH_JWK and body["kind"] == "aws-iam"
    cached = json.loads((tmp_path / "dk" / "status.json").read_text())
    assert (cached["rsa_kid"], cached["rsa_store"], cached["rsa_registered"]) == (kid, "aws-kms", True)
    assert st["rsa_registered"] is True


def test_an_older_canopy_web_that_drops_the_rsa_key_is_said_and_retried(cloud_runner, monkeypatch, tmp_path,
                                                                          rsa_key):
    _marker(tmp_path, rsa_key)
    st, _, logs = _enroll(cloud_runner, monkeypatch, reply_rsa_kid=None)
    assert st["rsa_registered"] is False
    assert any("did not register this box's RSA key" in line for line in logs)


def test_no_marker_enrolls_exactly_as_before(cloud_runner, monkeypatch, tmp_path):
    st, (body,), logs = _enroll(cloud_runner, monkeypatch)
    assert "rsa_public_jwk" not in body and "rsa_store" not in body
    assert set(body) == {"runner", "kind", "role_arn", "label", "proof", "ecdh_public_jwk", "ecdh_store"}
    cached = json.loads((tmp_path / "dk" / "status.json").read_text())
    assert not {"rsa_kid", "rsa_store", "rsa_registered"} & set(cached)
    assert not any("RSA" in line for line in logs)


def test_a_software_ecdh_box_sends_no_kms_rsa_key(cloud_runner, monkeypatch, tmp_path, rsa_key):
    """A box whose ECDH key is not in KMS keeps its RSA key where the CLI puts it (its own
    enrollment registers it); this file only ever names a KMS one."""
    _marker(tmp_path, rsa_key)
    _, (body,), _ = _enroll(cloud_runner, monkeypatch, ecdh_kind="software")
    assert "rsa_public_jwk" not in body


@pytest.mark.parametrize("marker", [
    "not json",
    json.dumps({"provider": "software", "public_der": ""}),
    json.dumps({"provider": "aws-kms", "public_der": "!!"}),
    json.dumps({"provider": "aws-kms", "public_der": base64.b64encode(b"\x30\x00").decode()}),
])
def test_a_bad_marker_is_one_log_line_and_no_rsa_key(cloud_runner, monkeypatch, tmp_path, marker):
    (tmp_path / "dk").mkdir(parents=True, exist_ok=True)
    (tmp_path / "dk" / "kms-rsa.json").write_text(marker)
    st, (body,), _ = _enroll(cloud_runner, monkeypatch)
    assert "rsa_public_jwk" not in body and st["status"] == "active"


# ── the -ecdh stack ──────────────────────────────────────────────────────────────────────

def test_the_stack_makes_an_rsa_key_beside_each_ecdh_key():
    text = (EC2 / "ecdh-kms.cfn.yaml").read_text()
    assert "  RsaKeys:\n    Type: String\n    Default: 'true'\n" in text
    blocks = {"RsaKey": "'alias/canopy-runner-rsa/${RoleName}'"}
    blocks.update({f"Unit{i}RsaKey": f"'alias/canopy-runner-rsa/${{RoleName}}/${{Runner{i}}}'" for i in range(1, 5)})
    for name, alias in blocks.items():
        start = text.index(f"  {name}:\n")
        block = text[start:text.index(f"  {name}Alias:\n")]
        assert "KeySpec: RSA_4096" in block and "KeyUsage: ENCRYPT_DECRYPT" in block
        # A vault key sealed to a deleted key is lost: never deleted with the stack or a slot.
        assert "DeletionPolicy: Retain" in block and "UpdateReplacePolicy: Retain" in block
        admin = block[block.index("Sid: AccountAdministersButCannotDecrypt"):block.index("Sid: OnlyBreakGlass")]
        for wide in ("kms:Decrypt", "kms:*", "kms:CreateGrant", "kms:PutKeyPolicy", "kms:ReEncrypt*"):
            assert f"- {wide}\n" not in admin, (name, wide)
        glass = block[block.index("Sid: OnlyBreakGlass"):block.index("Sid: OnlyThisRunnerDecrypts")]
        assert "- kms:CreateGrant\n" in glass and "- kms:PutKeyPolicy\n" in glass
        mine = block[block.index("Sid: OnlyThisRunnerDecrypts"):]
        assert "Principal: { AWS: !Ref RunnerRoleArn }" in mine
        assert "- kms:Decrypt\n" in mine and "- kms:GetPublicKey\n" in mine
        alias_block = text[text.index(f"  {name}Alias:\n"):][:400]
        assert "DeletionPolicy: Retain" in alias_block and alias in alias_block
    # A slot's RSA key comes only with its runner, and only when the stack makes RSA keys.
    assert "HasRunner1Rsa: !And [!Condition MakeRsaKeys, !Condition HasRunner1]" in text
