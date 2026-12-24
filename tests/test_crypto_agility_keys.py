"""Crypto agility, phase 2 (keys): a person's RSA-4096 key beside their P-256 one, a
machine's RSA key and its approval, and endorsements v3 stored (docs/architecture/vault-crypto.md
§ A person's keys, § A machine's keys, § Writers).

Every key and signature here is made with the normative reference
(docs/vault/zk-v3/zk_v3_reference.py §4, §7), so what the server accepts is the protocol.
"""
from __future__ import annotations

import os

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import Client

from apps.agents.credentials import zk, zk_endorse
from apps.agents.models import AgentVaultEndorsement, AgentVaultWrap
from apps.common import crypto_policy
from apps.common import crypto_registry as reg
from apps.harness import device_key_notify
from apps.harness.models import RunnerDeviceKey
from apps.passkeys.models import UserVaultKeyset
from apps.system import crypto_coverage
from tests.fixtures.crypto_agility import I, O, RSA_DEVICE_JWK, RSA_USER_JWK, v3, zk_world
from tests.fixtures.crypto_agility import header_jwk as _jwk

pytestmark = pytest.mark.django_db

# One approved machine, one person with a keyset (tests/fixtures/crypto_agility.py).
fleet = zk_world

U_PKCS8 = reg.unb64u(I["rsa_user_pkcs8_b64u"])


def _scalar(priv: ec.EllipticCurvePrivateKey) -> bytes:
    return priv.private_numbers().private_value.to_bytes(32, "big")


def _rsa_body(f, *, stash: bool = True, binder=None) -> dict:
    """The person's RSA key as the browser registers it: bound by their P-256 key."""
    body = {"public_jwk": RSA_USER_JWK, "binding": v3.rsa_binding(binder or f.member_priv, str(f.user.pk), RSA_USER_JWK)}
    if stash:
        body["stash"] = v3.rsa_stash(_scalar(f.member_priv), U_PKCS8, str(f.user.pk), I["rsa_user_kid"], os.urandom(12))
    return body


def _v3_seal(f, seal: dict) -> dict:
    """The keyset's one prf seal re-sealed as v3 — here with a KEK of our own, since only
    its shape reaches the server."""
    info = f"canopy-vault/v1/user-key|{f.user.pk}|{seal['cred']}"
    return v3.seal_keyset_v3(seal, os.urandom(32), info, _scalar(f.member_priv), U_PKCS8, os.urandom(12))


# ── a person's RSA key ───────────────────────────────────────────────────────────────


def test_a_person_adds_an_rsa_key_signed_by_their_vault_key_without_a_step_up(fleet):
    plain = Client()
    plain.force_login(fleet.user)  # no passkey step-up: the binding is what proves it
    res = plain.post("/api/vault/keyset/rsa", data=_rsa_body(fleet), content_type="application/json")
    assert res.status_code == 200, res.content
    out = res.json()
    assert out["rsa_kid"] == I["rsa_user_kid"] and out["rsa_public_jwk"] == RSA_USER_JWK
    assert out["rsa_binding"]["by_kid"] == reg.kid(fleet.keyset.public_jwk) and out["rsa_stash"]["alg"] == "scalar-hkdf"
    # Idempotent for the same key; a different RSA key under the same vault key is refused.
    assert plain.post("/api/vault/keyset/rsa", data=_rsa_body(fleet), content_type="application/json").status_code == 200
    other = {"public_jwk": RSA_DEVICE_JWK,
             "binding": v3.rsa_binding(fleet.member_priv, str(fleet.user.pk), RSA_DEVICE_JWK),
             "stash": _rsa_body(fleet)["stash"]}
    res = plain.post("/api/vault/keyset/rsa", data=other, content_type="application/json")
    assert res.status_code == 409 and res.json()["error"] == "zk_rsa_key_exists"


def test_an_rsa_key_not_signed_by_the_persons_own_vault_key_is_refused(fleet):
    stranger = ec.generate_private_key(ec.SECP256R1())
    body = _rsa_body(fleet, binder=stranger)
    res = fleet.client.post("/api/vault/keyset/rsa", data=body, content_type="application/json")
    assert res.status_code == 422, res.content  # by_kid is not their key
    body["binding"] = {**_rsa_body(fleet)["binding"], "sig": body["binding"]["sig"]}
    res = fleet.client.post("/api/vault/keyset/rsa", data=body, content_type="application/json")
    assert res.status_code == 422 and res.json()["error"] == "zk_bad_signature"
    small = {**RSA_USER_JWK, "n": RSA_USER_JWK["n"][:300]}
    res = fleet.client.post("/api/vault/keyset/rsa", data={**_rsa_body(fleet), "public_jwk": small},
                            content_type="application/json")
    assert res.status_code == 422
    assert not UserVaultKeyset.objects.get(user=fleet.user).rsa_kid


def test_while_a_v1_seal_remains_the_stash_is_required_and_kept(fleet):
    res = fleet.client.post("/api/vault/keyset/rsa", data=_rsa_body(fleet, stash=False), content_type="application/json")
    assert res.status_code == 422 and res.json()["error"] == "zk_rsa_seal_required"


def test_the_stash_goes_once_every_seal_is_v3_and_a_new_v1_seal_needs_it(fleet):
    assert fleet.client.post("/api/vault/keyset/rsa", data=_rsa_body(fleet),
                             content_type="application/json").status_code == 200
    (seal,) = UserVaultKeyset.objects.get(user=fleet.user).seals
    v3_seal = _v3_seal(fleet, seal)
    assert zk.check_seal(v3_seal) == v3_seal and zk.seal_version(v3_seal) == 3
    res = fleet.client.put("/api/vault/keyset", data={"public_jwk": fleet.keyset.public_jwk, "seals": [v3_seal]},
                           content_type="application/json")
    assert res.status_code == 200, res.content
    ks = UserVaultKeyset.objects.get(user=fleet.user)
    assert ks.rsa_stash == {} and ks.rsa_kid == I["rsa_user_kid"]  # P-256 no longer reaches the RSA key
    # A seal made now that holds only the scalar would never open the RSA key.
    res = fleet.client.put("/api/vault/keyset", data={"public_jwk": fleet.keyset.public_jwk, "seals": [seal]},
                           content_type="application/json")
    assert res.status_code == 422 and res.json()["error"] == "zk_rsa_seal_required"


def test_setup_may_carry_the_rsa_key_and_v3_seals_in_one_write(fleet):
    UserVaultKeyset.objects.filter(user=fleet.user).delete()
    (seal,) = fleet.keyset.seals
    body = {"public_jwk": fleet.keyset.public_jwk, "seals": [_v3_seal(fleet, seal)],
            "rsa": _rsa_body(fleet, stash=False)}
    res = fleet.client.put("/api/vault/keyset", data=body, content_type="application/json")
    assert res.status_code == 200, res.content
    assert res.json()["rsa_kid"] == I["rsa_user_kid"] and res.json()["rsa_stash"] == {}
    # A v3 seal with no RSA key beside it is refused.
    UserVaultKeyset.objects.filter(user=fleet.user).delete()
    res = fleet.client.put("/api/vault/keyset", data={**body, "rsa": None}, content_type="application/json")
    assert res.status_code == 422


def test_a_new_vault_key_drops_the_rsa_key_bound_to_the_old_one(fleet):
    assert fleet.client.post("/api/vault/keyset/rsa", data=_rsa_body(fleet),
                             content_type="application/json").status_code == 200
    new = ec.generate_private_key(ec.SECP256R1())
    (old_seal,) = UserVaultKeyset.objects.get(user=fleet.user).seals
    res = fleet.client.put("/api/vault/keyset", data={"public_jwk": v3.ec_jwk(new.public_key()), "seals": [old_seal],
                                                     "replace": True}, content_type="application/json")
    assert res.status_code == 200, res.content
    ks = UserVaultKeyset.objects.get(user=fleet.user)
    assert ks.rsa_kid == "" and ks.rsa_public_jwk == {} and ks.rsa_stash == {}


# ── a machine's RSA key ──────────────────────────────────────────────────────────────


def _register_rsa(f, sign, ecdh, rsa_jwk=RSA_DEVICE_JWK, store="secure-enclave-sealed"):
    body = {"runner": str(f.runner.pk), "public_jwk": _jwk(sign), "kind": "secure-enclave", "label": "mbp",
            "ecdh_public_jwk": v3.ec_jwk(ecdh.public_key()), "rsa_public_jwk": rsa_jwk, "rsa_store": store}
    return Client().post("/api/runner-device-keys/", data=body, content_type="application/json",
                         HTTP_AUTHORIZATION=f"Bearer {f.pat}")


def test_a_new_machine_registers_both_keys_and_one_approval_approves_both(fleet):
    sign, ecdh = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    res = _register_rsa(fleet, sign, ecdh)
    assert res.status_code == 201, res.content
    assert res.json()["rsa_kid"] == I["rsa_device_kid"]
    key = RunnerDeviceKey.objects.get(pk=res.json()["id"])
    assert key.status == "pending" and key.rsa_store == "secure-enclave-sealed" and not key.rsa_ready
    out = fleet.client.post(f"/api/runner-device-keys/{key.pk}/approve").json()
    assert out["status"] == "active" and out["rsa_kid"] == I["rsa_device_kid"] and not out["rsa_waiting"]
    key.refresh_from_db()
    assert key.rsa_ready and key.ecdh_ready and key.rsa_approved_by == fleet.user


def test_an_approved_machine_adding_an_rsa_key_is_one_approval_not_a_new_machine(fleet, monkeypatch):
    told = []
    monkeypatch.setattr(device_key_notify, "notify_pending_on_commit",
                        lambda key, **kw: told.append(kw))
    dk = fleet.device
    # The box re-posts its signing and ECDH keys, now with an RSA key beside them.
    body = {"runner": str(fleet.runner.pk), "public_jwk": dk.public_jwk, "kind": dk.kind, "label": "mbp",
            "ecdh_public_jwk": dk.ecdh_public_jwk, "rsa_public_jwk": RSA_DEVICE_JWK, "rsa_store": "software"}
    res = Client().post("/api/runner-device-keys/", data=body, content_type="application/json",
                        HTTP_AUTHORIZATION=f"Bearer {fleet.pat}")
    assert res.status_code == 200, res.content
    dk.refresh_from_db()
    # Still active and still reading with its approved ECDH key; the RSA key waits.
    assert dk.status == "active" and dk.ecdh_ready and dk.rsa_waiting and not dk.rsa_ready
    assert told == [{"reapproval": True, "adding_rsa": True}]
    rows = fleet.client.get(f"/api/runner-device-keys/?runner={fleet.runner.pk}").json()
    row = next(r for r in rows if r["id"] == str(dk.pk))
    assert row["rsa_waiting"] and not row["ecdh_waiting"] and row["status"] == "active" and not row["reapproval"]
    out = fleet.client.post(f"/api/runner-device-keys/{dk.pk}/approve").json()
    assert not out["rsa_waiting"] and out["status"] == "active"
    dk.refresh_from_db()
    assert dk.rsa_ready
    AgentVaultWrap.objects.create(agent=fleet.agent, kv=1, kind="device", device_key=dk, wrap=O["device_wrap"])
    # An RSA wrap it was given stays when its ECDH key changes, and goes when its RSA key does.
    assert AgentVaultWrap.objects.filter(device_key=dk).count() == 1
    from apps.harness.api_device_keys import set_ecdh, set_rsa
    new_ecdh = v3.ec_jwk(ec.generate_private_key(ec.SECP256R1()).public_key())
    set_ecdh(dk, new_ecdh, reg.kid(new_ecdh))
    assert AgentVaultWrap.objects.filter(device_key=dk).count() == 1
    set_rsa(dk, RSA_USER_JWK, I["rsa_user_kid"], "software")
    assert AgentVaultWrap.objects.filter(device_key=dk).count() == 0
    assert dk.rsa_waiting


def test_the_adding_an_rsa_key_notice_says_so(fleet, django_capture_on_commit_callbacks):
    from django.core import mail

    dk = fleet.device
    body = {"runner": str(fleet.runner.pk), "public_jwk": dk.public_jwk, "kind": dk.kind, "label": "mbp",
            "ecdh_public_jwk": dk.ecdh_public_jwk, "rsa_public_jwk": RSA_DEVICE_JWK, "rsa_store": "software"}
    mail.outbox.clear()
    with django_capture_on_commit_callbacks(execute=True):
        res = Client().post("/api/runner-device-keys/", data=body, content_type="application/json",
                            HTTP_AUTHORIZATION=f"Bearer {fleet.pat}")
    assert res.status_code == 200, res.content
    assert mail.outbox == []  # told through the unified alert, not a mail of its own
    from apps.attention.models import Alert

    (alert,) = Alert.objects.filter(kind="device_key_pending")
    assert alert.title == "Approve a security upgrade for box" and "the computer you approved before" in alert.body
    assert alert.subject_key.startswith(f"device_key_reapproval:{dk.pk}:rsa:")


def test_a_machine_rsa_key_that_is_not_rsa_4096_is_refused(fleet):
    sign, ecdh = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    res = _register_rsa(fleet, sign, ecdh, rsa_jwk={**RSA_DEVICE_JWK, "e": "Aw"})
    assert res.status_code == 422


# ── endorsements v3 and the recipients a writer reads ───────────────────────────────


def _approve_rsa(fleet) -> RunnerDeviceKey:
    dk = fleet.device
    dk.rsa_public_jwk, dk.rsa_kid = RSA_DEVICE_JWK, I["rsa_device_kid"]
    dk.rsa_approved_at, dk.rsa_approved_by = dk.ecdh_approved_at, fleet.user
    dk.save()
    return dk


def test_recipients_carry_rsa_keys_and_v3_endorsements_are_stored_and_served(fleet):
    _approve_rsa(fleet)
    assert fleet.client.post("/api/vault/keyset/rsa", data=_rsa_body(fleet),
                             content_type="application/json").status_code == 200
    agent_id = str(fleet.agent.pk)
    rs = {r["kind"]: r for r in zk_endorse.recipients(fleet.agent)}
    assert rs["device"]["rsa_kid"] == I["rsa_device_kid"] and rs["member"]["rsa_kid"] == I["rsa_user_kid"]
    assert rs["member"]["rsa_binding"]["by_kid"] == reg.kid(fleet.keyset.public_jwk)
    my_jwk = fleet.keyset.public_jwk
    e = v3.endorse(agent_id, "device", I["rsa_device_kid"], "rsa-oaep-4096", RSA_DEVICE_JWK, "es256",
                   fleet.member_priv, my_jwk, str(fleet.user.pk))
    item = {"kind": "device", "target": e["target"], "key_jkt": e["key_kid"], "by_jkt": e["by_kid"],
            "sig": e["sig"], "v": 3, "key_alg": "rsa-oaep-4096", "sig_alg": "es256"}
    res = fleet.client.post("/api/agents/eva/vault/zk/endorsements", data={"endorsements": [item]},
                            content_type="application/json")
    assert res.status_code == 200, res.content
    # Signed by the person's own RSA key (rsa-pss-4096) too: served with what links it to their P-256 key.
    rsa_priv = serialization.load_der_private_key(U_PKCS8, None)
    e2 = v3.endorse(agent_id, "member", str(fleet.user.pk), "rsa-oaep-4096", RSA_USER_JWK, "rsa-pss-4096",
                    rsa_priv, RSA_USER_JWK, str(fleet.user.pk))
    item2 = {"kind": "member", "target": e2["target"], "key_jkt": e2["key_kid"], "by_jkt": e2["by_kid"],
             "sig": e2["sig"], "v": 3, "key_alg": "rsa-oaep-4096", "sig_alg": "rsa-pss-4096"}
    res = fleet.client.post("/api/agents/eva/vault/zk/endorsements", data={"endorsements": [item2]},
                            content_type="application/json")
    assert res.status_code == 200, res.content
    rows = {(r.kind, r.key_alg) for r in AgentVaultEndorsement.objects.filter(agent=fleet.agent)}
    assert {("device", "rsa-oaep-4096"), ("member", "rsa-oaep-4096")} <= rows
    served = [x for x in zk_endorse.endorsements(fleet.agent) if x.get("v") == 3]
    by_kind = {x["kind"]: x for x in served}
    assert by_kind["device"]["sig_alg"] == "es256" and by_kind["device"]["by_public_jwk"] == my_jwk
    assert v3.verify_endorsement({**e, "by_kid": by_kind["device"]["by_jkt"]}, agent_id, by_kind["device"]["by_public_jwk"])
    m = by_kind["member"]
    assert m["by_public_jwk"] == RSA_USER_JWK and m["by_ec_public_jwk"] == my_jwk
    assert m["by_rsa_binding"]["by_kid"] == reg.kid(my_jwk)
    res = fleet.client.get("/api/agents/eva/vault/zk/recipients")
    assert res.status_code == 200, res.content
    assert any(x.get("v") == 3 for x in res.json()["endorsements"])


def test_a_v3_endorsement_is_refused_for_a_key_that_is_not_a_readers_or_a_bad_signature(fleet):
    _approve_rsa(fleet)
    agent_id = str(fleet.agent.pk)
    my_jwk = fleet.keyset.public_jwk
    e = v3.endorse(agent_id, "device", I["rsa_user_kid"], "rsa-oaep-4096", RSA_USER_JWK, "es256",
                   fleet.member_priv, my_jwk, str(fleet.user.pk))
    item = {"kind": "device", "target": e["target"], "key_jkt": e["key_kid"], "by_jkt": e["by_kid"], "sig": e["sig"],
            "v": 3, "key_alg": "rsa-oaep-4096", "sig_alg": "es256"}
    res = fleet.client.post("/api/agents/eva/vault/zk/endorsements", data={"endorsements": [item]},
                            content_type="application/json")
    assert res.status_code == 422 and res.json()["error"] == "zk_invalid_target"
    good = v3.endorse(agent_id, "device", I["rsa_device_kid"], "rsa-oaep-4096", RSA_DEVICE_JWK, "es256",
                      fleet.member_priv, my_jwk, str(fleet.user.pk))
    bad = {**item, "target": good["target"], "key_jkt": good["key_kid"], "sig": e["sig"]}
    res = fleet.client.post("/api/agents/eva/vault/zk/endorsements", data={"endorsements": [bad]},
                            content_type="application/json")
    assert res.status_code == 422 and res.json()["error"] == "zk_bad_signature"


def test_a_v3_endorsement_is_not_mistaken_for_a_v1_one_by_the_keeper_paths(fleet):
    dk = _approve_rsa(fleet)
    AgentVaultEndorsement.objects.create(agent=fleet.agent, kind="device", target=dk.ecdh_jkt, key_jkt=dk.ecdh_jkt,
                                         endorser=fleet.user, endorser_jkt="x", sig="s", key_alg="rsa-oaep-4096",
                                         sig_alg="es256")
    assert zk_endorse.endorsements_of_device([fleet.agent.pk], dk.ecdh_jkt) == []


# ── coverage ─────────────────────────────────────────────────────────────────────────


def test_coverage_reports_who_holds_an_rsa_key(fleet, settings):
    out = crypto_coverage.report()["rsa"]
    assert out["people"] == {"with": 0, "without": 1, "p256_reachable": 0, "disallowed": 0}
    assert out["machines"]["none"] == 1
    _approve_rsa(fleet)
    assert fleet.client.post("/api/vault/keyset/rsa", data=_rsa_body(fleet),
                             content_type="application/json").status_code == 200
    out = crypto_coverage.report()["rsa"]
    assert out["people"]["with"] == 1 and out["people"]["p256_reachable"] == 1
    assert out["machines"]["approved"] == 1
    settings.CRYPTO_POLICY = crypto_policy.TARGET_POLICY
    out = crypto_coverage.report()
    assert out["rsa"]["people"]["disallowed"] == 1  # the stash: the end state cannot keep it


# ── what a member's client grants, endorses and rotates from ─────────────────────────


def test_wrap_targets_and_wraps_carry_rsa_keys(fleet):
    _approve_rsa(fleet)
    assert fleet.client.post("/api/vault/keyset/rsa", data=_rsa_body(fleet),
                             content_type="application/json").status_code == 200
    state = zk.state(fleet.agent)
    pending = {t["kind"]: t for t in state["pending"]}
    assert pending["device"]["rsa_kid"] == I["rsa_device_kid"] and pending["device"]["rsa_public_jwk"] == RSA_DEVICE_JWK
    assert pending["member"]["rsa_kid"] == I["rsa_user_kid"] and pending["member"]["rsa_binding"]["sig_alg"] == "es256"
    res = fleet.client.get("/api/agents/eva/vault/zk")
    assert res.status_code == 200, res.content
    out = {t["kind"]: t for t in res.json()["pending"]}
    assert out["device"]["rsa_kid"] == I["rsa_device_kid"] and out["member"]["rsa_kid"] == I["rsa_user_kid"]
    # A machine whose RSA key waits for approval is offered nothing RSA.
    RunnerDeviceKey.objects.filter(pk=fleet.device.pk).update(rsa_approved_at=None)
    assert "rsa_kid" not in {t["kind"]: t for t in zk.state(fleet.agent)["pending"]}["device"]
