"""canopy-aws-broker: one hour of a read-only role, for an agent with a runner of its own.

Pinned here: which agent asks comes from the uid's entry in runners.json, so a runner that
serves several agents, another agent's runner, an unlisted agent, an unknown uid and an
unvended role all get a refusal and NO STS call; so does a request without a pinned voucher's
signature over (this agent, THIS runner's KMS key), whether it is missing, forged, signed by
someone else, for another agent or for another key; the session is stamped with the agent and
the runner; keys are cached per uid; the STS request is a signed AssumeRole whose XML answer
becomes credential_process JSON; the one-line framing over a real Unix socket; `--install`
writes its unit; and the file stays stdlib-only (it runs on the box's system python3, as root).
"""
from __future__ import annotations

import ast
import base64
import importlib.util
import io
import json
import os
import pathlib
import socket
import sys
import tempfile
import threading
import urllib.parse

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

_DIR = pathlib.Path(__file__).resolve().parent.parent
_PATH = _DIR / "aws_broker.py"

RUNNERS = {
    1001: {"id": "dimagi", "kind": "tree", "slug": "", "name": "cloud-ec2-2", "uid": 1001, "kms_key": "k-tree"},
    1002: {"id": "agent-hal", "kind": "agent", "slug": "hal", "name": "cloud-devops-agent-hal", "uid": 1002,
           "kms_key": "k-hal"},
    1003: {"id": "agent-eva", "kind": "agent", "slug": "eva", "name": "cloud-devops-agent-eva", "uid": 1003,
           "kms_key": "k-eva"},
    # A tree runner never counts as an agent's, whatever else its entry says.
    1004: {"id": "odd", "kind": "tree", "slug": "hal", "name": "odd", "uid": 1004, "kms_key": "k-hal"},
    1005: {"id": "agent-ada", "kind": "agent", "slug": "ada", "name": "cloud-devops-agent-ada", "uid": 1005,
           "kms_key": "k-ada"},
    1006: {"id": "agent-ada2", "kind": "agent", "slug": "ada", "name": "keyless", "uid": 1006},
}


def _jwk(priv) -> dict:
    n = priv.public_key().public_numbers()
    b = lambda i: base64.urlsafe_b64encode(i.to_bytes(32, "big")).rstrip(b"=").decode()  # noqa: E731
    return {"kty": "EC", "crv": "P-256", "x": b(n.x), "y": b(n.y)}


def _sign(priv, msg: str) -> str:
    r, s = decode_dss_signature(priv.sign(msg.encode(), ec.ECDSA(hashes.SHA256())))
    return base64.urlsafe_b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).rstrip(b"=").decode()


VOUCHER = ec.generate_private_key(ec.SECP256R1())
STRANGER = ec.generate_private_key(ec.SECP256R1())
KEYS = {name: _jwk(ec.generate_private_key(ec.SECP256R1())) for name in ("k-tree", "k-hal", "k-eva", "k-ada")}


class FakeKms:
    def __init__(self):
        self.calls = []

    def public_key(self, key_id):
        self.calls.append(key_id)
        return KEYS[key_id]


def _load():
    spec = importlib.util.spec_from_file_location("aws_broker", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


@pytest.fixture
def ab(monkeypatch):
    mod = _load()
    jwk = _jwk(VOUCHER)
    monkeypatch.setattr(mod, "VOUCHERS", {mod.thumbprint(jwk): jwk})
    return mod


def vouch(ab, agent, key="k-hal", signer=VOUCHER, by=None, agent_id=None):
    jkt = ab.thumbprint(KEYS[key])
    aid = agent_id or ab.AGENT_IDS[agent]
    return {"key_jkt": jkt, "by_jkt": by or ab.thumbprint(_jwk(VOUCHER)),
            "sig": _sign(signer, f"canopy-vault/v1/endorse|{aid}|device|{jkt}|{jkt}")}


class FakeSts:
    def __init__(self):
        self.calls = []

    def role_arn(self, role):
        return f"arn:aws:iam::858923557655:role/{role}"

    def assume(self, role_arn, **kw):
        self.calls.append({"role_arn": role_arn, **kw})
        return {"Version": 1, "AccessKeyId": "ASIA", "SecretAccessKey": "s", "SessionToken": "t",
                "Expiration": "2099-01-01T00:00:00Z", "RoleArn": role_arn}


def _ask(ab, sts, cache, uid=1002, kms=None, **req):
    if "vouches" not in req:
        agent = RUNNERS.get(uid, {}).get("slug") or "hal"
        key = RUNNERS.get(uid, {}).get("kms_key") or "k-hal"
        req["vouches"] = [vouch(ab, agent, key=key)] if agent in ab.AGENT_IDS else []
    return ab.answer(json.dumps(req).encode(), uid, RUNNERS, sts, cache, kms or FakeKms())


@pytest.mark.parametrize("uid, req, why", [
    (0, {"role": "labs-read"}, "not a runner"),
    (1002, {"role": "labs-readwrite"}, "does not vend"),
    (1002, {"role": "labs-config"}, "does not vend"),
    (1001, {"role": "labs-read"}, "several agents"),
    (1001, {"role": "labs-read", "agent": "hal"}, "several agents"),   # saying so is not being so
    (1004, {"role": "labs-read", "agent": "hal"}, "several agents"),
    (1003, {"role": "labs-read"}, "not for eva"),
    (1003, {"role": "labs-read", "agent": "hal"}, "another agent"),
    (1002, {"role": "labs-read", "agent": "ada"}, "another agent"),
])
def test_refused_without_asking_aws(ab, uid, req, why):
    sts = FakeSts()
    out = _ask(ab, sts, ab.Cache(), uid=uid, **req)
    assert why in out["error"] and out["refused"] is True
    assert sts.calls == []


def test_ada_gets_it_on_her_own_runner(ab):
    sts = FakeSts()
    assert "AccessKeyId" in _ask(ab, sts, ab.Cache(), uid=1005, role="labs-read")
    assert sts.calls[0]["source_identity"] == "canopy-agent-ada"


@pytest.mark.parametrize("vouches", [
    pytest.param([], id="none"),
    pytest.param(None, id="null"),
    pytest.param("nope", id="not-a-list"),
    pytest.param(lambda ab: [vouch(ab, "hal", signer=STRANGER)], id="forged-by-the-voucher's-name"),
    pytest.param(lambda ab: [vouch(ab, "hal", signer=STRANGER, by=ab.thumbprint(_jwk(STRANGER)))],
                 id="someone-not-pinned"),
    pytest.param(lambda ab: [vouch(ab, "hal", agent_id="5")], id="for-another-agent"),
    pytest.param(lambda ab: [vouch(ab, "hal", key="k-eva")], id="for-another-runner's-key"),
    pytest.param(lambda ab: [{**vouch(ab, "hal"), "key_jkt": "x"}], id="names-another-key"),
    pytest.param(lambda ab: [{**vouch(ab, "hal"), "sig": "AA"}], id="short-signature"),
])
def test_refused_without_a_vouch_for_this_agent_on_this_key(ab, vouches):
    sts = FakeSts()
    vouches = vouches(ab) if callable(vouches) else vouches
    out = _ask(ab, sts, ab.Cache(), role="labs-read", vouches=vouches)
    assert "vouched" in out["error"] and out["refused"] is True
    assert sts.calls == []


def test_a_runner_with_no_key_of_its_own_is_refused(ab):
    sts = FakeSts()
    out = _ask(ab, sts, ab.Cache(), uid=1006, role="labs-read", vouches=[vouch(ab, "ada", key="k-ada")])
    assert out["refused"] is True and "no key of its own" in out["error"]
    assert sts.calls == []


def test_the_vouch_is_checked_even_with_keys_cached(ab):
    sts, cache = FakeSts(), ab.Cache()
    assert "AccessKeyId" in _ask(ab, sts, cache, role="labs-read")
    assert _ask(ab, sts, cache, role="labs-read", vouches=[])["refused"] is True


def test_one_good_vouch_among_junk_is_enough(ab):
    sts = FakeSts()
    vs = ["junk", {"key_jkt": 1}, vouch(ab, "hal", signer=STRANGER), vouch(ab, "hal")]
    assert "AccessKeyId" in _ask(ab, sts, ab.Cache(), role="labs-read", vouches=vs)


def test_a_kms_failure_is_an_error_not_a_refusal(ab):
    class Down(FakeKms):
        def public_key(self, key_id):
            raise RuntimeError("KMS GetPublicKey answered 400 AccessDeniedException")

    sts = FakeSts()
    out = _ask(ab, sts, ab.Cache(), role="labs-read", kms=Down())
    assert "AccessDenied" in out["error"] and "refused" not in out and sts.calls == []


def test_the_pinned_voucher_is_jonathans_vault_key():
    mod = _load()
    ((jkt, jwk),) = mod.VOUCHERS.items()
    assert mod.thumbprint(jwk) == jkt == "WWx6TS76cA9tIlca158Y5ALUoPiWtf2yEN1tUwgUyG4"
    assert mod.AGENT_IDS == {"hal": "3", "ada": "5"}
    assert set(mod.AGENT_IDS) == set().union(*(agents for _, agents in mod.ROLES.values()))


def test_p256_verify_agrees_with_cryptography(ab):
    jwk = _jwk(VOUCHER)
    sig = _sign(VOUCHER, "hello")
    assert ab.p256_verify(jwk, b"hello", sig)
    assert not ab.p256_verify(jwk, b"hellO", sig)
    assert not ab.p256_verify(_jwk(STRANGER), b"hello", sig)
    assert not ab.p256_verify({**jwk, "y": jwk["x"]}, b"hello", sig)     # not on the curve
    assert not ab.p256_verify(jwk, b"hello", "!!")


def test_a_refusal_holds_when_the_agents_own_runner_has_keys_cached(ab):
    sts, cache = FakeSts(), ab.Cache()
    assert "AccessKeyId" in _ask(ab, sts, cache, role="labs-read")
    assert "AccessKeyId" not in _ask(ab, sts, cache, uid=1001, role="labs-read", agent="hal")


@pytest.mark.parametrize("line", [b"nope", b"[]", b"\xff"])
def test_a_malformed_request_is_an_error(ab, line):
    sts = FakeSts()
    assert "error" in ab.answer(line, 1002, RUNNERS, sts, ab.Cache(), FakeKms())
    assert sts.calls == []


def test_session_is_stamped_with_the_agent_and_runner_and_cached(ab):
    sts, cache = FakeSts(), ab.Cache()
    out = _ask(ab, sts, cache, role="labs-read", agent="hal")
    assert out["AccessKeyId"] == "ASIA" and out["Version"] == 1
    (call,) = sts.calls
    assert call["role_arn"].endswith(":role/labs-jj-observe-readonly")
    assert call["source_identity"] == "canopy-agent-hal"
    assert call["session_name"] == "cloud-devops-agent-hal.hal"
    assert call["tags"] == {"runner": "cloud-devops-agent-hal", "agent": "hal", "delivery": "box"}
    assert _ask(ab, sts, cache, role="labs-read") == out
    assert len(sts.calls) == 1                      # served from the cache


def test_nearly_expired_keys_are_minted_again(ab):
    sts, cache = FakeSts(), ab.Cache()
    cache.put((1002, "labs-read", "hal"), {"Expiration": "2000-01-01T00:00:00Z"})
    _ask(ab, sts, cache, role="labs-read")
    assert len(sts.calls) == 1


def test_an_aws_failure_is_an_error_not_a_refusal(ab):
    class Down(FakeSts):
        def assume(self, role_arn, **kw):
            raise RuntimeError("STS AssumeRole answered 403 AccessDenied")

    out = _ask(ab, Down(), ab.Cache(), role="labs-read")
    assert "AccessDenied" in out["error"] and "refused" not in out


_STS_XML = b"""<AssumeRoleResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
<AssumeRoleResult><Credentials><AccessKeyId>ASIAX</AccessKeyId><SecretAccessKey>sec</SecretAccessKey>
<SessionToken>tok</SessionToken><Expiration>2026-10-29T18:00:00Z</Expiration></Credentials>
</AssumeRoleResult></AssumeRoleResponse>"""


class _Creds:
    def get(self):
        return {"access_key": "AKIA", "secret_key": "x", "token": "itok", "expires_at": 9e9}


def test_sts_assume_role_is_signed_and_parsed(ab):
    seen = {}

    def opener(req, timeout=None):
        seen["url"], seen["body"], seen["headers"] = req.full_url, req.data.decode(), dict(req.headers)
        return io.BytesIO(_STS_XML)

    sts = ab.Sts(creds=_Creds(), opener=opener)
    out = sts.assume("arn:aws:iam::1:role/labs-jj-observe-readonly", session_name="b.hal",
                     source_identity="canopy-runner-b", tags={"agent": "hal", "runner": "b"})
    assert out == {"Version": 1, "AccessKeyId": "ASIAX", "SecretAccessKey": "sec",
                   "SessionToken": "tok", "Expiration": "2026-10-29T18:00:00Z",
                   "RoleArn": "arn:aws:iam::1:role/labs-jj-observe-readonly"}
    body = dict(urllib.parse.parse_qsl(seen["body"]))
    assert seen["url"] == "https://sts.us-east-1.amazonaws.com/"
    assert body["Action"] == "AssumeRole" and body["SourceIdentity"] == "canopy-runner-b"
    assert body["DurationSeconds"] == "3600"
    assert {body["Tags.member.1.Key"], body["Tags.member.2.Key"]} == {"agent", "runner"}
    assert seen["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIA/")
    assert "/sts/aws4_request" in seen["headers"]["Authorization"]
    assert seen["headers"]["X-amz-security-token"] == "itok"


def test_one_line_over_a_real_unix_socket(ab):
    sts = FakeSts()
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        path = os.path.join(d, "s")
        server = ab.Broker(path, sts, FakeKms(), runners_loader=lambda: RUNNERS, uid_of=lambda s: 1002)
        server.cache = ab.Cache()
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.connect(path)
            c.sendall(json.dumps({"role": "labs-read", "agent": "hal", "vouches": [vouch(ab, "hal")]}).encode()
                      + b"\n")
            reply = json.loads(c.makefile().readline())
            c.close()
        finally:
            server.shutdown()
            server.server_close()
    assert reply["SessionToken"] == "t"


def test_install_writes_its_unit_and_starts_it(ab, tmp_path):
    calls = []
    unit = tmp_path / "canopy-aws-broker.service"
    assert ab.install(run=lambda argv, **kw: calls.append(argv), unit_path=unit) is True
    assert f"ExecStart=/usr/bin/python3 {_PATH}" in unit.read_text()
    assert ["systemctl", "enable", "--now", "--no-block", "canopy-aws-broker.service"] in calls
    calls.clear()
    assert ab.install(run=lambda argv, **kw: calls.append(argv), unit_path=unit) is False
    assert ["systemctl", "restart", "--no-block", "canopy-aws-broker.service"] not in calls


def test_stdlib_only():
    tree = ast.parse(_PATH.read_text())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module.split(".")[0])
    # `cryptography` is the system python's own, imported only when a sealed session is opened.
    assert mods - set(sys.stdlib_module_names) == {"kms_broker", "cryptography"}
    top = {a.name for n in tree.body if isinstance(n, ast.Import) for a in n.names}
    top |= {n.module for n in tree.body if isinstance(n, ast.ImportFrom)}
    assert not any(m.startswith("cryptography") for m in top)


def test_install_restarts_a_running_broker_when_its_code_changed(ab, tmp_path, monkeypatch):
    for n in ("aws_broker.py", "kms_broker.py"):
        (tmp_path / n).write_bytes((_DIR / n).read_bytes())
    monkeypatch.setattr(ab, "__file__", str(tmp_path / "aws_broker.py"))
    calls, unit = [], tmp_path / "u.service"
    run = lambda argv, **kw: calls.append(argv)  # noqa: E731
    assert ab.install(run=run, unit_path=unit) is True
    assert ab.install(run=run, unit_path=unit) is False
    calls.clear()
    (tmp_path / "aws_broker.py").write_text("# newer\n")
    assert ab.install(run=run, unit_path=unit) is True
    assert ["systemctl", "restart", "--no-block", "canopy-aws-broker.service"] in calls


def test_only_the_read_only_role_is_vended(ab):
    assert {name for name, _ in ab.ROLES.values()} == {"labs-jj-observe-readonly"}


# ── a turn user on a tree runner (the turn broker's `ct-<runner>-<agent>`) ─────────────────

TURN_USERS = {2001: "ct-dimagi-ada", 2002: "ct-dimagi-hal", 2003: "ct-dimagi-eva",
              2004: "ct-agent-hal-hal", 2005: "someone", 2006: "ct-gone-ada"}
CHARTER_TAIL = ("|f-1|{jkt}|858923557655|arn:aws:iam::858923557655:role/canopy-fleet-x|jj@example.org"
                "|scope=tree|2026-12-10T12:19:27Z")


def _users(uid):
    return TURN_USERS.get(uid, "")


def charter(ab, tree="dimagi", key="k-tree", signer=VOUCHER, by=None, tail=CHARTER_TAIL):
    jkt = ab.thumbprint(KEYS[key])
    statement = f"canopy-vault/v1/charter|{tree}" + tail.format(jkt=jkt)
    return {"statement": statement, "by_jkt": by or ab.thumbprint(_jwk(VOUCHER)), "sig": _sign(signer, statement)}


TREE_RUNNERS = {**RUNNERS, 1001: {**RUNNERS[1001], "workspace": "dimagi"}}


def _ask_turn(ab, sts, cache, uid, **req):
    return ab.answer(json.dumps(req).encode(), uid, TREE_RUNNERS, sts, cache, FakeKms(), user_of=_users)


def test_turn_broker_and_aws_broker_name_turn_users_alike(ab):
    spec = importlib.util.spec_from_file_location("turn_broker", _DIR / "turn_broker.py")
    tb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tb)  # type: ignore[union-attr]
    for rid, slug in [("dimagi", "ada"), ("marshellis", "a-very-long-agent-name-indeedx"), ("x", "hal")]:
        assert ab.turn_user(rid, slug) == tb.turn_user(rid, slug)


def test_adas_turn_user_on_a_tree_runner_gets_it_with_her_vouch(ab):
    sts = FakeSts()
    out = _ask_turn(ab, sts, ab.Cache(), 2001, role="labs-read", vouches=[vouch(ab, "ada", key="k-tree")])
    assert "AccessKeyId" in out
    (call,) = sts.calls
    assert call["source_identity"] == "canopy-agent-ada"
    assert call["tags"] == {"runner": "cloud-ec2-2", "agent": "ada", "delivery": "box"}


def test_a_turn_user_gets_it_with_the_trees_fleet_charter(ab):
    sts = FakeSts()
    assert "AccessKeyId" in _ask_turn(ab, sts, ab.Cache(), 2002, role="labs-read", charters=[charter(ab)])
    assert sts.calls[0]["source_identity"] == "canopy-agent-hal"


@pytest.mark.parametrize("uid, req, why", [
    (2003, {"role": "labs-read"}, "nor the turn user"),          # eva is in no role
    (2005, {"role": "labs-read"}, "nor the turn user"),
    (2004, {"role": "labs-read"}, "nor the turn user"),          # an agent runner's name, not a tree's
    (2006, {"role": "labs-read"}, "nor the turn user"),          # a tree runner that is not here
    (1001, {"role": "labs-read", "agent": "ada"}, "several agents"),   # the tree runner itself
    (2001, {"role": "labs-read", "agent": "hal"}, "another agent"),
    (2001, {"role": "labs-config"}, "does not vend"),
])
def test_turn_users_refused_without_asking_aws(ab, uid, req, why):
    sts = FakeSts()
    req = {**req, "vouches": [vouch(ab, "ada", key="k-tree"), vouch(ab, "hal", key="k-tree")],
           "charters": [charter(ab)]}
    out = _ask_turn(ab, sts, ab.Cache(), uid, **req)
    assert why in out["error"] and out["refused"] is True
    assert sts.calls == []


@pytest.mark.parametrize("make", [
    pytest.param(lambda ab: [], id="none"),
    pytest.param(lambda ab: [charter(ab, tree="marshellis")], id="another-tree"),
    pytest.param(lambda ab: [charter(ab, key="k-hal")], id="another-key"),
    pytest.param(lambda ab: [charter(ab, signer=STRANGER)], id="forged"),
    pytest.param(lambda ab: [charter(ab, signer=STRANGER, by=ab.thumbprint(_jwk(STRANGER)))], id="not-pinned"),
    pytest.param(lambda ab: [charter(ab, tail=CHARTER_TAIL.replace("scope=tree", "scope=one"))], id="scope"),
    pytest.param(lambda ab: [{**charter(ab), "statement": "canopy-vault/v1/endorse|5|device|x|x"}], id="not-a-charter"),
    pytest.param(lambda ab: "nope", id="not-a-list"),
])
def test_a_turn_user_is_refused_without_a_charter_for_this_tree_and_key(ab, make):
    sts = FakeSts()
    out = _ask_turn(ab, sts, ab.Cache(), 2002, role="labs-read", charters=make(ab))
    assert "vouched" in out["error"] and out["refused"] is True and sts.calls == []


def test_a_charter_does_not_stand_in_for_an_agents_own_runner(ab):
    sts = FakeSts()
    out = ab.answer(json.dumps({"role": "labs-read", "charters": [charter(ab, key="k-hal")]}).encode(),
                    1002, TREE_RUNNERS, sts, ab.Cache(), FakeKms(), user_of=_users)
    assert out["refused"] is True and sts.calls == []
