"""canopy-aws-broker `open_chat_secret`: a secret shared with a chat, for the turn driving that chat.

A turn run as its agent's own user cannot reach the machine's key. Pinned here, over real seals: it
gets its own chat's secret in every format a browser writes; which chat is its own comes from the
kernel's turn and root's note, never the request; and nothing else sealed to the runner opens.
"""
from __future__ import annotations

import json

import broker_base
import pytest
from test_aws_broker_sealed import EC_KEY, OTHER_EC, RUNNERS, USERS, Kms, Sts, ab, v1, v3
from test_aws_broker_sealed import RSA_KEY as RSA
from cryptography.hazmat.primitives.asymmetric import ec

CHAT, OTHER_CHAT = "b0ab46b4-4f83-4943-b7ba-86592e51cc96", "7171053a-3a68-4e17-a860-672f32a1134b"
TURN, HALS, NO_CHAT = (f"0f3c2a1e-1111-4222-8333-44445555666{n}" for n in (6, 7, 8))
VALUE = "gd_pat_very-secret-\u00e9"


@pytest.fixture(autouse=True)
def turns(tmp_path, monkeypatch):
    for turn, slug, chat in ((TURN, "eva", CHAT), (HALS, "hal", OTHER_CHAT), (NO_CHAT, "eva", "")):
        folder = tmp_path / "dimagi" / "turns" / turn
        folder.mkdir(parents=True)
        broker_base.leave_turn_note(folder, slug, chat)
    monkeypatch.setattr(ab, "TURNS_ROOT", tmp_path)


def seal(fmt="zks1", binding=f"session:{CHAT}", name="GODADDY_PAT", key=EC_KEY):
    nonce, jwk = b"\x07" * 12, v1.jwk(key.public_key())
    if fmt == "zks1":
        return v1.seal_value(VALUE, binding, name, 0, [("device", v1.jkt(key.public_key()), key.public_key())],
                             [ec.generate_private_key(ec.SECP256R1())], [nonce])
    if fmt == "zks3-ec":
        return v3.seal_value(VALUE, binding, name, 0, [("ecdh-es", "device", v3.kid(jwk), jwk)],
                             [{"nonce": nonce, "ephemeral": ec.generate_private_key(ec.SECP256R1())}])
    rjwk = v3.rsa_jwk(RSA.public_key())
    return v3.seal_value(VALUE, binding, name, 0, [("rsa-oaep-4096", "device", v3.kid(rjwk), rjwk)], [{"nonce": nonce}])


def ask(uid=2001, in_turn=TURN, /, **req):
    req = {"op": "open_chat_secret", "name": "GODADDY_PAT", **req}
    return ab.answer(json.dumps(req).encode(), uid, RUNNERS, Sts(), ab.Cache(), Kms(),
                     user_of=lambda u: USERS.get(u, ("", "")), turn=in_turn)


@pytest.mark.parametrize("fmt", ["zks1", "zks3-ec", "zks3-rsa"])
def test_a_turn_gets_its_own_chats_secret(fmt):
    assert ask(value_zk=seal(fmt)) == {"value": VALUE}


def test_ready_says_it_could_without_one():
    assert ask() == {"ready": True}


@pytest.mark.parametrize("uid, turn, req, why", [
    (2002, TURN, {}, "not an agent's turn"),          # hal's user, in eva's turn
    (2001, HALS, {}, "not an agent's turn"),
    (2001, "", {}, "not an agent's turn"),            # the kernel names no turn, whatever the request says
    (2001, "", {"turn": TURN, "slug": "eva"}, "not an agent's turn"),
    (2001, "0f3c2a1e-1111-4222-8333-444455556660", {}, "not an agent's turn"),
    (2004, TURN, {}, "not an agent's turn"),
    (1001, TURN, {}, "not an agent's turn"),          # the runner itself has the KMS broker
    (0, TURN, {}, "not an agent's turn"),
    (2001, NO_CHAT, {}, "drives no chat"),
    (2001, TURN, {"name": "a|b"}, "only a chat's secret"),
    (2001, TURN, {"name": None}, "only a chat's secret"),
    (2001, TURN, {"value_zk": {"a": 1}}, "only a chat's secret"),
])
def test_refused_before_anything_is_opened(uid, turn, req, why):
    out = ask(uid, turn, **{"value_zk": seal(), **req})
    assert why in out["error"] and out["refused"] is True


@pytest.mark.parametrize("value, why", [
    pytest.param(lambda: seal(binding=f"session:{OTHER_CHAT}"), "did not open", id="another-chats"),
    pytest.param(lambda: seal("zks3-rsa", binding=f"session:{OTHER_CHAT}"), "did not open", id="another-chats-rsa"),
    pytest.param(lambda: seal(binding="3"), "did not open", id="a-vault-value"),
    pytest.param(lambda: seal(binding="aws-grant:87"), "did not open", id="an-aws-session"),
    pytest.param(lambda: seal(name="OTHER"), "did not open", id="another-name"),
    pytest.param(lambda: seal(key=OTHER_EC), "not sealed to this machine", id="another-machine"),
    pytest.param(lambda: "zks1:%%%", "not readable", id="junk"),
])
def test_nothing_else_sealed_to_the_runner_opens(value, why, capsys):
    out = ask(value_zk=value(), binding=f"session:{OTHER_CHAT}")   # a binding it names counts for nothing
    assert why in out["error"] and out["refused"] is True
    assert "secret-" not in json.dumps(out) + capsys.readouterr().out


def test_the_record_names_the_turn_and_never_the_value(capsys):
    line = json.dumps({"op": "open_chat_secret", "name": "GODADDY_PAT", "value_zk": seal()}).encode()
    ab._record(line, 2001, {"value": VALUE}, TURN)
    said = capsys.readouterr().out
    assert '"op": "open_chat_secret"' in said and TURN in said and "very-secret" not in said
