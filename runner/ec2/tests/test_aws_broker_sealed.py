"""canopy-aws-broker `open_session`: an approved AWS session, for the turn user it is for.

Pinned here, with values sealed by the normative references (docs/vault/zk-v1, zk-v3) and real
keys: every format an approver's browser writes (zks1, zks3 to the P-256 key, zks3 to the RSA key)
opens; only the caller's own agent's session, of the role asked for, in this account, is handed
over, whatever the request says; anything else sealed to the same runner key (a vault value, a
role key, another binding) does not open; and nothing opened reaches a refusal or the log.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

_DIR = pathlib.Path(__file__).resolve().parent.parent
_VAULT = _DIR.parent.parent / "docs" / "vault"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


ab = _load("aws_broker_sealed_under_test", _DIR / "aws_broker.py")
v1 = _load("zk_v1_reference", _VAULT / "zk-v1" / "zk_v1_reference.py")
v3 = _load("zk_v3_reference", _VAULT / "zk-v3" / "zk_v3_reference.py")

EC_KEY, OTHER_EC = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=4096)
ACCOUNT = "858923557655"
RUNNERS = {
    1001: {"id": "dimagi", "kind": "tree", "name": "fleet-1", "uid": 1001, "kms_key": "k-ec", "rsa_kms_key": "k-rsa"},
    1002: {"id": "agent-hal", "kind": "agent", "slug": "hal", "name": "own", "uid": 1002, "kms_key": "k-ec"},
}
H = "/var/lib/canopy-turns"
USERS = {2001: ("ct-dimagi-eva", f"{H}/dimagi/home/eva"), 2002: ("ct-dimagi-hal", f"{H}/dimagi/home/hal"),
         2003: ("ct-agent-hal-hal", f"{H}/agent-hal/home/hal"), 2004: ("someone", "/home/someone")}
SESSION = {"Version": 1, "AccessKeyId": "ASIAEVA", "SecretAccessKey": "very-secret", "SessionToken": "tok-secret",
           "Expiration": "2099-01-01T00:00:00Z"}
RW = f"arn:aws:sts::{ACCOUNT}:assumed-role/labs-jj-agent-readwrite/canopy-eva"


class Kms:
    """KMS over real keys: ECDH derive and OAEP decrypt."""

    def public_key(self, key_id):
        assert key_id == "k-ec"
        return v1.jwk(EC_KEY.public_key())

    def derive(self, key_id, peer):
        point = b"\x04" + v1.unb64u(peer["x"]) + v1.unb64u(peer["y"])
        return EC_KEY.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point))

    def rsa_public_key(self, key_id):
        assert key_id == "k-rsa"
        return v3.rsa_jwk(RSA_KEY.public_key())

    def decrypt(self, key_id, ct):
        return RSA_KEY.decrypt(ct, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(),
                                                label=None))


class Sts:
    def __init__(self, arn=RW):
        self.arn, self.asked = arn, []

    def account(self):
        return ACCOUNT

    def role_arn(self, role):
        return f"arn:aws:iam::{ACCOUNT}:role/{role}"

    def caller_arn(self, session):
        self.asked.append(session["AccessKeyId"])
        return self.arn


def seal(fmt="zks1", doc=SESSION, binding="aws-grant:87", name="AWS_SESSION", key=EC_KEY):
    text, nonce = json.dumps(doc), b"\x07" * 12
    jwk = v1.jwk(key.public_key())
    if fmt == "zks1":
        return v1.seal_value(text, binding, name, 0, [("device", v1.jkt(key.public_key()), key.public_key())],
                             [ec.generate_private_key(ec.SECP256R1())], [nonce])
    if fmt == "zks3-ec":
        return v3.seal_value(text, binding, name, 0, [("ecdh-es", "device", v3.kid(jwk), jwk)],
                             [{"nonce": nonce, "ephemeral": ec.generate_private_key(ec.SECP256R1())}])
    rjwk = v3.rsa_jwk(RSA_KEY.public_key())
    return v3.seal_value(text, binding, name, 0, [("rsa-oaep-4096", "device", v3.kid(rjwk), rjwk)], [{"nonce": nonce}])


def ask(uid=2001, sts=None, **req):
    req = {"op": "open_session", "agent": "eva", "role": "labs-readwrite", "binding": "aws-grant:87", **req}
    return ab.answer(json.dumps(req).encode(), uid, RUNNERS, sts or Sts(), ab.Cache(), Kms(),
                     user_of=lambda u: USERS.get(u, ("", "")))


@pytest.mark.parametrize("fmt", ["zks1", "zks3-ec", "zks3-rsa"])
def test_an_agents_turn_user_gets_its_own_approved_session(fmt):
    out = ask(value_zk=seal(fmt))
    assert out == {**SESSION, "RoleArn": f"arn:aws:iam::{ACCOUNT}:role/labs-jj-agent-readwrite"}


def test_ready_says_a_session_could_be_opened_without_one():
    sts = Sts()
    assert ask(sts=sts) == {"ready": True} and sts.asked == []


@pytest.mark.parametrize("uid, req, why", [
    (2002, {}, "not the turn user"),                    # hal's turn user, asking as eva
    (2003, {"agent": "hal"}, "not the turn user"),      # an agent runner's name, not a tree's
    (2004, {}, "not the turn user"),
    (1001, {}, "not the turn user"),                    # the runner itself has the KMS broker
    (0, {}, "not the turn user"),
    (2001, {"agent": "../eva"}, "not the turn user"),
    (2001, {"role": "admin"}, "opens no sessions"),
    (2001, {"binding": "3"}, "only a grant's session"),                    # an agent's vault
    (2001, {"binding": "aws-role:labs-readwrite"}, "only a grant's session"),   # the role's own key
    (2001, {"binding": "aws-grant:87|x"}, "only a grant's session"),
    (2001, {"binding": None}, "only a grant's session"),
    (2001, {"value_zk": {"a": 1}}, "only a grant's session"),
])
def test_refused_before_anything_is_opened(uid, req, why):
    sts = Sts()
    out = ask(uid, sts, **{"value_zk": seal(), **req})
    assert why in out["error"] and out["refused"] is True and sts.asked == []


@pytest.mark.parametrize("value, why", [
    pytest.param(lambda: seal(binding="3", name="GITHUB_TOKEN"), "did not open", id="a-vault-value"),
    pytest.param(lambda: seal(binding="aws-role:labs-readwrite", name="AWS_ACCESS_KEY"), "did not open", id="role-key"),
    pytest.param(lambda: seal(binding="aws-grant:88"), "did not open", id="another-grant"),
    pytest.param(lambda: seal("zks3-rsa", binding="3", name="GITHUB_TOKEN"), "did not open", id="a-vault-value-rsa"),
    pytest.param(lambda: seal(key=OTHER_EC), "not sealed to this machine", id="another-machine"),
    pytest.param(lambda: seal("zks3-ec", key=OTHER_EC), "not sealed to this machine", id="another-machine-v3"),
    pytest.param(lambda: seal(doc={"AccessKeyId": "very-secret"}), "not an AWS session", id="not-a-session"),
    pytest.param(lambda: "zk1:AAAA", "not a sealed value", id="vault-ciphertext"),
    pytest.param(lambda: "zks1:%%%", "not readable", id="junk"),
    pytest.param(lambda: "zks3:" + v1.b64u(b'{"v":3,"kv":0,"r":7}'), "not readable", id="junk-v3"),
])
def test_nothing_else_sealed_to_the_runner_opens(value, why, capsys):
    sts = Sts()
    out = ask(sts=sts, value_zk=value())
    assert why in out["error"] and out["refused"] is True and sts.asked == []
    assert "secret" not in json.dumps(out) + capsys.readouterr().out


@pytest.mark.parametrize("arn", [
    pytest.param(RW.replace("canopy-eva", "canopy-hal"), id="another-agents"),
    pytest.param(RW.replace("canopy-eva", "canopy-eva-2"), id="a-longer-name"),
    pytest.param(RW.replace("agent-readwrite", "agent-config"), id="another-role"),
    pytest.param(RW.replace(ACCOUNT, "111111111111"), id="another-account"),
    pytest.param(f"arn:aws:iam::{ACCOUNT}:user/canopy-eva", id="a-user"),
    pytest.param("", id="aws-says-nothing"),
])
def test_only_a_session_aws_says_is_this_agents_is_handed_over(arn, capsys):
    out = ask(sts=Sts(arn), value_zk=seal())
    assert "AWS says this is not eva's session" in out["error"] and out["refused"] is True
    assert "secret" not in json.dumps(out) + capsys.readouterr().out


def test_an_expired_session_is_an_error_that_carries_none_of_it():
    class Expired(Sts):
        def caller_arn(self, session):
            raise RuntimeError("AWS does not accept the session (GetCallerIdentity answered 403)")

    out = ask(sts=Expired(), value_zk=seal())
    assert "does not accept" in out["error"] and "refused" not in out and "secret" not in json.dumps(out)


def test_caller_arn_is_asked_with_the_sessions_own_keys():
    import io

    seen = {}

    def opener(req, timeout=None):
        seen.update(body=req.data.decode(), headers=dict(req.headers))
        return io.BytesIO(b'<GetCallerIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
                          b"<GetCallerIdentityResult><Arn>arn:x</Arn></GetCallerIdentityResult>"
                          b"</GetCallerIdentityResponse>")

    assert ab.Sts(creds=object(), opener=opener).caller_arn(SESSION) == "arn:x"
    assert seen["body"].startswith("Action=GetCallerIdentity")
    assert "Credential=ASIAEVA/" in seen["headers"]["Authorization"]
    assert seen["headers"]["X-amz-security-token"] == "tok-secret"
