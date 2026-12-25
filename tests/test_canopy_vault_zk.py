"""Canopy Vault Phase 2, server half: the zero-knowledge vault.

canopy-web never encrypts or decrypts a ZK value; these tests build every wrap,
seal and value with the NORMATIVE reference (docs/vault/zk-v1/zk_v1_reference.py)
— so a round trip here is the real protocol, end to end, with canopy-web as the
store in the middle — and pin each endpoint's rules.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import uuid
from types import SimpleNamespace

import pytest
from canopy_sdk.jose import make_dpop_proof
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents import services
from apps.agents.credentials import pat_rotation, vault_engine, zk, zk_seal
from apps.agents.models import (
    Agent,
    AgentAdmin,
    AgentCredential,
    AgentCredentialAlert,
    AgentCredentialRead,
    AgentLicense,
    AgentPatRotation,
    AgentVaultEndorsement,
    AgentVaultWrap,
    Vault,
    VaultKeeperRefusal,
    VaultKeyWrap,
    VaultSecret,
)
from apps.agents.schemas import ZkWrapIn
from apps.events.models import SettingChange
from apps.harness.models import Runner, RunnerAssignment, RunnerDeviceKey
from apps.passkeys.models import Passkey, UserVaultKeyset
from apps.passkeys.testing import grant_step_up
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.access_helpers import editors_run
from tests.fixtures.built_once import built_once
from tests.fixtures.crypto_agility import header_jwk as _jwk
from tests.fixtures.vault_zk import VECTORS, ref
from tests.token_helpers import pat_token

pytestmark = pytest.mark.django_db

RESOLVE = "/api/agents/eva/credentials/resolve"
HTU = f"http://testserver{RESOLVE}"
ZK = "/api/agents/eva/vault/zk"


# ---- a fleet with one ZK-capable device and one person with a keyset ---------------

class Fleet:
    pass


def _add_passkey(user, cred: str = "cred-1") -> Passkey:
    return Passkey.objects.create(user=user, credential_id=ref.b64u(cred.encode()), public_key=b"x",
                                  prf_enabled=True)


def _make_keyset(user, cred_id: str):
    """A person's keyset exactly as the browser makes one: a key pair, its
    scalar sealed under a (here, fake) PRF output for one passkey."""
    priv = ec.generate_private_key(ec.SECP256R1())
    scalar = priv.private_numbers().private_value.to_bytes(32, "big")
    seal = ref.seal_user_key(scalar, str(user.pk), cred_id, os.urandom(32), os.urandom(16), os.urandom(12))
    ks = UserVaultKeyset.objects.create(user=user, public_jwk=ref.jwk(priv.public_key()), seals=[seal])
    return priv, ks


@built_once
def fleet(client):
    f = Fleet()
    f.user = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    f.ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=f.user)
    WorkspaceMembership.objects.create(workspace=f.ws, user=f.user, role=WorkspaceMembership.OWNER)
    f.agent = Agent.objects.create(slug="eva", name="Eva", workspace=f.ws, owner=f.user,
                                   runtime_secrets=["CANOPY_WEB_PAT", "kindora"])
    editors_run(f.agent)
    f.runner = Runner.objects.create(name="box", kind=Runner.CLOUD, owner=f.user, status=Runner.ONLINE, workspace=f.ws,
                                     last_heartbeat_at=timezone.now(), capabilities={})
    RunnerAssignment.objects.create(agent=f.agent, runner=f.runner, rank=0)
    client.force_login(f.user)
    grant_step_up(client)
    f.client = client
    f.pat = pat_token(f.user)
    f.sign = ec.generate_private_key(ec.SECP256R1())
    f.ecdh = ec.generate_private_key(ec.SECP256R1())
    f.device = _register(f, f.sign, f.ecdh)
    assert f.client.post(f"/api/runner-device-keys/{f.device.pk}/approve").status_code == 200
    f.device.refresh_from_db()
    f.passkey = _add_passkey(f.user)
    f.member_priv, f.keyset = _make_keyset(f.user, f.passkey.credential_id)
    f.vk = os.urandom(32)
    f.recovery = os.urandom(32)
    # Stored in plaintext before the agent has a vault key: sealed to its readers (the
    # approved device, the owner's keyset), the agent zero-knowledge at kv 0.
    res = client.put("/api/agents/eva/credentials", data={"values": {"CANOPY_WEB_PAT": "pat-value",
                                                                     "kindora": "kin-value"}},
                     content_type="application/json")
    assert res.status_code == 200, res.content
    f.agent.refresh_from_db()
    return f


def _register(f, sign, ecdh=None, runner=None) -> RunnerDeviceKey:
    body = {"runner": str((runner or f.runner).pk), "public_jwk": _jwk(sign), "kind": "secure-enclave",
            "label": "mbp"}
    if ecdh is not None:
        body["ecdh_public_jwk"] = ref.jwk(ecdh.public_key())
    res = Client().post("/api/runner-device-keys/", data=body, content_type="application/json",
                        HTTP_AUTHORIZATION=f"Bearer {f.pat}")
    assert res.status_code in (200, 201), res.content
    return RunnerDeviceKey.objects.get(pk=res.json()["id"])


def _aid(f) -> str:
    return str(f.agent.pk)


def _keyless(f) -> None:
    """Make eva an agent with no vault key and nothing stored: how a new one starts."""
    AgentCredential.objects.filter(agent=f.agent).delete()
    Agent.objects.filter(pk=f.agent.pk).update(zk_kv=0)


def device_wrap(f, kv=1, vk=None, key=None, ecdh=None) -> dict:
    key, ecdh = key or f.device, ecdh or f.ecdh
    info = ref.device_info(_aid(f), kv, key.ecdh_jkt)
    return {"kind": "device", "target": str(key.pk),
            "wrap": ref.wrap_ecdh_es(vk or f.vk, ecdh.public_key(), info,
                                     ec.generate_private_key(ec.SECP256R1()), os.urandom(12))}


def member_wrap(f, kv=1, vk=None, user=None, pub=None) -> dict:
    user = user or f.user
    pub = pub or f.member_priv.public_key()
    info = ref.member_info(_aid(f), kv, str(user.pk))
    return {"kind": "member", "target": str(user.pk),
            "wrap": ref.wrap_ecdh_es(vk or f.vk, pub, info, ec.generate_private_key(ec.SECP256R1()),
                                     os.urandom(12))}


def recovery_wrap(f, kv=1, vk=None, r=None) -> dict:
    return {"kind": "recovery", "target": None,
            "wrap": ref.wrap_recovery(vk or f.vk, _aid(f), kv, r or f.recovery, os.urandom(16), os.urandom(12))}


def zk_values(f, plain: dict, kv=1, vk=None) -> list[dict]:
    return [{"name": n, "value_zk": ref.encrypt_value(vk or f.vk, _aid(f), n, kv, v, os.urandom(12))}
            for n, v in plain.items()]


PLAIN = {"CANOPY_WEB_PAT": "pat-value", "kindora": "kin-value"}


def _enable(f, *, wraps=None, values=None, kv=1, client=None, **headers):
    body = {"kv": kv,
            "wraps": wraps if wraps is not None else [member_wrap(f), device_wrap(f), recovery_wrap(f)],
            "values": values if values is not None else zk_values(f, PLAIN)}
    return (client or f.client).post(f"{ZK}/enable", data=body, content_type="application/json", **headers)


def _resolve(f, key=None, refs=None):
    url = RESOLVE + (f"?refs={refs}" if refs is not None else "")
    return Client().get(url, HTTP_AUTHORIZATION=f"Bearer {f.pat}",
                        HTTP_DPOP=make_dpop_proof(key or f.sign, "GET", HTU),
                        HTTP_X_CANOPY_TURN_ID="t-1")


# ---- the normative files and the shape checks ----------------------------------------

def test_the_committed_reference_reproduces_the_committed_vectors():
    assert ref.vectors() == VECTORS


def test_shape_checks_accept_every_vector_output():
    out = VECTORS["outputs"]
    zk.check_value_zk(out["value"])
    zk.check_ecdh_wrap(out["device_wrap"])
    zk.check_ecdh_wrap(out["member_wrap"])
    zk.check_recovery_wrap(out["recovery_wrap"])
    zk.check_seal(out["user_key_seal"])


@pytest.mark.parametrize("mutate", [
    lambda w: w | {"alg": "ECDH-ES"},
    lambda w: w | {"n": w["n"] + "AA"},
    lambda w: w | {"ct": w["ct"][:-4]},
    lambda w: w | {"epk": w["epk"][:-2]},
    lambda w: w | {"epk": "Ag" + w["epk"][2:]},  # not an uncompressed point
    lambda w: w | {"n": w["n"] + "="},  # padding
    lambda w: w | {"extra": "x"},
    lambda w: {k: v for k, v in w.items() if k != "ct"},
])
def test_shape_checks_refuse_a_malformed_wrap(mutate):
    with pytest.raises(zk.ZkError) as exc:
        zk.check_ecdh_wrap(mutate(dict(VECTORS["outputs"]["device_wrap"])))
    assert exc.value.code == "zk_invalid_shape"


@pytest.mark.parametrize("value", ["zk2:AAAA", "AAECAwQFBgcICQoL", "zk1:AAECAwQ", "zk1:+/+/" * 10, 42])
def test_shape_checks_refuse_a_malformed_value(value):
    with pytest.raises(zk.ZkError):
        zk.check_value_zk(value)


def test_shape_checks_accept_the_passphrase_seal_and_refuse_a_variant():
    seal = VECTORS["outputs"]["user_key_seal_2skd"]
    zk.check_seal(seal)
    for bad in (seal | {"i": 100000}, seal | {"i": True}, seal | {"kdf": "argon2"},
                seal | {"cred": "x"}, {k: v for k, v in seal.items() if k != "kdf"}):
        with pytest.raises(zk.ZkError):
            zk.check_seal(bad)


def test_a_keyset_may_hold_passkey_and_passphrase_seals(fleet):
    seals = fleet.keyset.seals + [VECTORS["outputs"]["user_key_seal_2skd"]]
    res = fleet.client.put("/api/vault/keyset", data={"public_jwk": fleet.keyset.public_jwk, "seals": seals},
                           content_type="application/json")
    assert res.status_code == 200, res.content
    assert [s["alg"] for s in res.json()["seals"]] == ["prf", "2skd"]
    # Deleting the passkey leaves the passphrase seal.
    fleet.client.delete(f"/api/passkeys/{fleet.passkey.pk}")
    fleet.keyset.refresh_from_db()
    assert [s["alg"] for s in fleet.keyset.seals] == ["2skd"]


def test_shape_checks_refuse_a_malformed_recovery_wrap_or_seal():
    with pytest.raises(zk.ZkError):
        zk.check_recovery_wrap(VECTORS["outputs"]["recovery_wrap"] | {"s": "AAAA"})
    with pytest.raises(zk.ZkError):
        zk.check_seal(VECTORS["outputs"]["user_key_seal"] | {"alg": "ecdh-es"})


# ---- the person's keyset ---------------------------------------------------------------

def test_keyset_get_names_the_prf_input_of_the_reference(client):
    user = get_user_model().objects.create_user(username="p", email="p@dimagi.com")
    client.force_login(user)
    res = client.get("/api/vault/keyset")
    assert res.status_code == 404
    body = res.json()
    assert body["error"] == "no_vault_keyset" and body["exists"] is False and body["user_id"] == str(user.pk)
    assert body["prf_input"] == ref.b64u(ref.prf_input(str(user.pk)))


def test_keyset_put_needs_a_browser_step_up_and_your_own_passkey(client):
    user = get_user_model().objects.create_user(username="p", email="p@dimagi.com")
    pk = _add_passkey(user)
    client.force_login(user)
    priv = ec.generate_private_key(ec.SECP256R1())
    seal = ref.seal_user_key(b"\x01" * 32, str(user.pk), pk.credential_id, os.urandom(32),
                             os.urandom(16), os.urandom(12))
    body = {"public_jwk": ref.jwk(priv.public_key()), "seals": [seal]}
    res = client.put("/api/vault/keyset", data=body, content_type="application/json")
    assert res.status_code == 403 and res.json()["error"] == "step_up_required"
    res = Client().put("/api/vault/keyset", data=body, content_type="application/json",
                       HTTP_AUTHORIZATION=f"Bearer {pat_token(user)}")
    assert res.status_code == 403
    grant_step_up(client)
    stranger = dict(seal, cred=ref.b64u(b"someone-elses"))
    res = client.put("/api/vault/keyset", data=body | {"seals": [stranger]}, content_type="application/json")
    assert res.status_code == 422 and res.json()["error"] == "zk_unknown_passkey"
    res = client.put("/api/vault/keyset", data=body, content_type="application/json")
    assert res.status_code == 200, res.content
    got = res.json()
    assert got["exists"] and got["public_jwk"] == ref.jwk(priv.public_key())
    assert got["passkeys"] == [{"credential_id": pk.credential_id, "label": "", "prf_enabled": True,
                                "sealed": True}]


def test_a_new_keyset_needs_replace_and_drops_member_wraps(fleet):
    assert _enable(fleet).status_code == 200
    other = ec.generate_private_key(ec.SECP256R1())
    seal = ref.seal_user_key(b"\x02" * 32, str(fleet.user.pk), fleet.passkey.credential_id,
                             os.urandom(32), os.urandom(16), os.urandom(12))
    body = {"public_jwk": ref.jwk(other.public_key()), "seals": [seal]}
    res = fleet.client.put("/api/vault/keyset", data=body, content_type="application/json")
    assert res.status_code == 409 and res.json()["error"] == "zk_keyset_exists"
    res = fleet.client.put("/api/vault/keyset", data=body | {"replace": True}, content_type="application/json")
    assert res.status_code == 200
    assert not AgentVaultWrap.objects.filter(kind="member").exists()
    pending = fleet.client.get(ZK).json()["pending"]
    assert [(p["kind"], p["target"]) for p in pending] == [("member", str(fleet.user.pk))]


def test_deleting_a_passkey_drops_its_seal(fleet):
    res = fleet.client.delete(f"/api/passkeys/{fleet.passkey.pk}")
    assert res.status_code == 204
    fleet.keyset.refresh_from_db()
    assert fleet.keyset.seals == []


def test_registration_records_prf_support(client, settings):
    from apps.passkeys.testing import SoftAuthenticator

    user = get_user_model().objects.create_user(username="p", email="p@dimagi.com")
    client.force_login(user)
    auth = SoftAuthenticator()
    options = client.post("/api/passkeys/register/begin").json()["options"]
    cred = auth.create(options)
    cred["clientExtensionResults"] = {"prf": {"enabled": True}}
    res = client.post("/api/passkeys/register/finish", data={"credential": cred, "label": "mac"},
                      content_type="application/json")
    assert res.status_code == 201, res.content
    assert res.json()["prf_enabled"] is True
    assert Passkey.objects.get(user=user).prf_enabled is True


# ---- enable ------------------------------------------------------------------------------

def test_enable_puts_every_value_under_the_new_vault_key(fleet):
    res = _enable(fleet)
    assert res.status_code == 200, res.content
    state = res.json()
    assert state["enabled"] and state["kv"] == 1 and state["agent_id"] == _aid(fleet)
    assert sorted(w["kind"] for w in state["wraps"]) == ["device", "member", "recovery"]
    assert state["pending"] == [] and state["values"] is None
    dev = next(w for w in state["wraps"] if w["kind"] == "device")
    assert dev["public_jwk"] == ref.jwk(fleet.ecdh.public_key())
    for cred in AgentCredential.objects.filter(agent=fleet.agent):
        assert cred.value_zk.startswith("zk1:") and cred.kv == 1
    status = fleet.client.get("/api/agents/eva/credentials/status").json()
    assert {r["source"] for r in status} == {"canopy-web-zk"}
    # The recovery code opens the vault key; the member wrap opens with the keyset.
    rec = AgentVaultWrap.objects.get(kind="recovery").wrap
    code = ref.recovery_code(fleet.recovery)
    assert ref.unwrap_recovery(rec, _aid(fleet), 1, ref.parse_recovery_code(code)) == fleet.vk
    mem = AgentVaultWrap.objects.get(kind="member").wrap
    assert ref.unwrap_ecdh_es(mem, fleet.member_priv, ref.member_info(_aid(fleet), 1, str(fleet.user.pk))) \
        == fleet.vk


def test_enable_is_audited_without_the_ciphertext(fleet):
    assert _enable(fleet).status_code == 200
    row = SettingChange.objects.filter(operation="enable_agent_zk").get()
    assert row.request["body"]["values"] == "[redacted]"


@pytest.mark.parametrize("wraps, code", [
    (lambda f: [member_wrap(f), device_wrap(f)], "zk_recovery_required"),
    (lambda f: [member_wrap(f), recovery_wrap(f), recovery_wrap(f)], "zk_invalid_shape"),
    (lambda f: [member_wrap(f), member_wrap(f), recovery_wrap(f)], "zk_invalid_shape"),
    (lambda f: [member_wrap(f) | {"wrap": {"alg": "ecdh-es"}}, recovery_wrap(f)], "zk_invalid_shape"),
    (lambda f: [member_wrap(f) | {"target": "99999"}, recovery_wrap(f)], "zk_invalid_target"),
    (lambda f: [member_wrap(f), device_wrap(f) | {"target": "not-a-uuid"}, recovery_wrap(f)],
     "zk_invalid_shape"),
])
def test_enable_refuses_a_bad_wrap_set(fleet, wraps, code):
    res = _enable(fleet, wraps=wraps(fleet))
    assert res.status_code == 422 and res.json()["error"] == code, res.content
    assert Agent.objects.get(pk=fleet.agent.pk).zk_kv == 0
    assert AgentCredential.objects.get(name="CANOPY_WEB_PAT").value_zk.startswith("zks1:")


def test_enable_needs_every_stored_value(fleet):
    res = _enable(fleet, values=zk_values(fleet, {"CANOPY_WEB_PAT": "pat-value"}))
    assert res.status_code == 422 and res.json()["error"] == "zk_values_incomplete"
    assert "kindora" in res.json()["detail"]


def test_enable_refuses_kv_other_than_1_and_a_second_enable(fleet):
    assert _enable(fleet, kv=2).json()["error"] == "zk_kv_mismatch"
    assert _enable(fleet).status_code == 200
    res = _enable(fleet)
    assert res.status_code == 409 and res.json()["error"] == "zk_already_enabled"


def test_enable_refuses_a_device_key_that_is_pending_or_has_no_ecdh_key(fleet):
    plain_key = _register(fleet, ec.generate_private_key(ec.SECP256R1()))  # no ECDH key
    fleet.client.post(f"/api/runner-device-keys/{plain_key.pk}/approve")
    pend = _register(fleet, ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1()))
    for key in (plain_key, pend):
        wraps = [member_wrap(fleet), recovery_wrap(fleet),
                 {"kind": "device", "target": str(key.pk), "wrap": device_wrap(fleet)["wrap"]}]
        res = _enable(fleet, wraps=wraps)
        assert res.status_code == 422 and res.json()["error"] == "zk_invalid_target"


def test_enable_from_a_browser_needs_a_step_up_and_a_token_does_not(fleet):
    grant_step_up(fleet.client, seconds=-1)
    res = _enable(fleet)
    assert res.status_code == 403 and res.json()["error"] == "step_up_required"
    res = _enable(fleet, client=Client(), HTTP_AUTHORIZATION=f"Bearer {fleet.pat}")
    assert res.status_code == 200, res.content


def test_enable_by_token_with_only_a_device_wrap_the_caller_owns(fleet):
    # The canopy CLI acts as its device: it may enable without a keyset of its
    # own, as long as a member (here, the owner's keyset) is wrapped too.
    other = get_user_model().objects.create_user(username="o", email="o@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet.ws, user=other, role=WorkspaceMembership.EDITOR)
    AgentAdmin.objects.create(agent=fleet.agent, user=other, granted_by=fleet.user)
    UserVaultKeyset.objects.filter(user=fleet.user).delete()
    o_priv, _ = _make_keyset(other, _add_passkey(other, "o-cred").credential_id)
    wraps = [member_wrap(fleet, user=other, pub=o_priv.public_key()), device_wrap(fleet), recovery_wrap(fleet)]
    res = _enable(fleet, wraps=wraps, client=Client(), HTTP_AUTHORIZATION=f"Bearer {fleet.pat}")
    assert res.status_code == 200, res.content


def test_enable_as_a_device_before_anyone_has_a_keyset(fleet):
    # The CLI enables as its device (a runner the caller owns); the owner's
    # member wrap is granted later.
    UserVaultKeyset.objects.all().delete()
    res = _enable(fleet, wraps=[device_wrap(fleet), recovery_wrap(fleet)], client=Client(),
                  HTTP_AUTHORIZATION=f"Bearer {fleet.pat}")
    assert res.status_code == 200, res.content
    body = _resolve(fleet).json()
    assert body["agent_id"] == _aid(fleet)
    state = fleet.client.get(ZK).json()
    dev = state["wraps"][0] if state["wraps"][0]["kind"] == "device" else state["wraps"][1]
    assert dev["ecdh_public_jwk"] == ref.jwk(fleet.ecdh.public_key()) and dev["ecdh_jkt"] == fleet.device.ecdh_jkt


def test_enable_refuses_a_set_the_caller_cannot_open(fleet):
    other = get_user_model().objects.create_user(username="o", email="o@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet.ws, user=other, role=WorkspaceMembership.EDITOR)
    AgentAdmin.objects.create(agent=fleet.agent, user=other, granted_by=fleet.user)
    o_priv, _ = _make_keyset(other, _add_passkey(other, "o-cred").credential_id)
    wraps = [member_wrap(fleet, user=other, pub=o_priv.public_key()), recovery_wrap(fleet)]
    res = _enable(fleet, wraps=wraps)
    assert res.status_code == 422 and res.json()["error"] == "zk_caller_wrap_required"


def test_only_an_admin_reaches_the_zk_routes(fleet):
    editor = get_user_model().objects.create_user(username="e", email="e@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet.ws, user=editor, role=WorkspaceMembership.EDITOR)
    c = Client()
    c.force_login(editor)
    grant_step_up(c)
    assert c.get(ZK).status_code == 403
    assert _enable(fleet, client=c).status_code == 403


# ---- after enable: a value enters under the vault key ----------------------------------------

def test_a_write_once_there_is_a_key_is_zk1_from_a_holder_never_plaintext(fleet):
    assert _enable(fleet).status_code == 200
    # There is no reveal: canopy-web cannot open a value.
    assert fleet.client.post("/api/agents/eva/credentials/CANOPY_WEB_PAT/reveal").status_code in (404, 405)
    # Plaintext would be sealed to today's readers and lost to every machine approved later: refused.
    put = lambda body: fleet.client.put("/api/agents/eva/credentials", data=body,  # noqa: E731
                                        content_type="application/json")
    res = put({"values": {"NEW_KEY": "x"}})
    assert res.status_code == 409 and res.json()["error"] == "zk_vault_key_required", res.content
    assert not AgentCredential.objects.filter(name="NEW_KEY").exists()
    # A holder of the key sends zk1 at the current kv, stored as sent.
    [v] = zk_values(fleet, {"NEW_KEY": "x"})
    assert put({"values": {"NEW_KEY": v["value_zk"]}}).json()["error"] == "zk_kv_mismatch"
    assert put({"values": {"NEW_KEY": v["value_zk"]}, "kv": 2}).json()["error"] == "zk_kv_mismatch"
    res = put({"values": {"NEW_KEY": v["value_zk"]}, "kv": 1})
    assert res.status_code == 200, res.content
    row = AgentCredential.objects.get(name="NEW_KEY")
    assert (row.value_zk, row.kv) == (v["value_zk"], 1)
    assert ref.decrypt_value(fleet.vk, _aid(fleet), "NEW_KEY", 1, row.value_zk) == "x"
    # The generic value write takes no value sealed to readers once there is a key either.
    sealed = zk_seal.seal_for_agent(_agent(fleet), "OTHER", "y")
    res = fleet.client.put(f"{ZK}/values", data={"kv": 1, "values": [{"name": "OTHER", "value_zk": sealed}]},
                           content_type="application/json")
    assert res.status_code == 409 and res.json()["error"] == "zk_vault_key_required"


def _plant_sealed(f, name: str, plaintext: str) -> str:
    """A value locked to its readers of the moment at kv > 0, as canopy-web once stored what it
    minted: what the conversion on `/settings/vault-grants` re-locks under the key."""
    agent = _agent(f)
    value = zk_seal.seal_for_agent(agent, name, plaintext)
    AgentCredential.objects.update_or_create(agent=agent, name=name, defaults={"value_zk": value, "kv": agent.zk_kv})
    return value


# ---- resolve ---------------------------------------------------------------------------------

def test_zk_resolve_hands_out_ciphertext_and_the_devices_wrap(fleet):
    assert _enable(fleet).status_code == 200
    res = _resolve(fleet)
    assert res.status_code == 200, res.content
    body = res.json()
    assert body["zk"] is True and body["kv"] == 1
    vk = ref.unwrap_ecdh_es(body["wrap"], fleet.ecdh,
                            ref.device_info(_aid(fleet), 1, fleet.device.ecdh_jkt))
    assert vk == fleet.vk
    got = {n: ref.decrypt_value(vk, _aid(fleet), n, 1, v) for n, v in body["values"].items()}
    assert got == PLAIN
    assert set(AgentCredentialRead.objects.values_list("name", flat=True)) == set(PLAIN)
    # Scoped by `?refs=`.
    assert set(_resolve(fleet, refs="kindora").json()["values"]) == {"kindora"}


def test_zk_resolve_needs_a_device_proof(fleet):
    assert _enable(fleet).status_code == 200
    res = Client().get(RESOLVE, HTTP_AUTHORIZATION=f"Bearer {fleet.pat}")
    assert res.status_code == 401 and res.json()["error"] == "device_proof_required"
    assert res.json()["reason"] == "no_valid_proof"


def test_a_device_without_a_wrap_gets_409_and_the_owner_an_alert(fleet):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    res = _resolve(fleet)
    assert res.status_code == 409
    body = res.json()
    assert res["content-type"] == "application/problem+json" and body["status"] == 409
    assert {k: body[k] for k in ("error", "kv", "device_key")} == {
        "error": "zk_wrap_missing", "kv": 1, "device_key": str(fleet.device.pk)}
    alert = AgentCredentialAlert.objects.get()
    assert alert.kind == "zk-wrap-missing" and alert.runner_id == fleet.runner.pk
    # Says whose machine, what is missing and that it was never given the key.
    assert alert.user.email in alert.detail and "never given" in alert.detail
    assert not AgentCredentialRead.objects.exists()


# ---- who a wrap wait is told to (`zk.wrap_route`) ---------------------------------------------

def _endorse(f, *, age=None):
    AgentVaultEndorsement.objects.create(agent=f.agent, kind="device", target=f.device.ecdh_jkt,
                                         key_jkt=f.device.ecdh_jkt, endorser=f.user,
                                         endorser_jkt="x", sig="x")
    if age is not None:
        AgentVaultEndorsement.objects.update(created_at=timezone.now() - age)


def _unified_tick(monkeypatch):
    """Run the alert clock over the `vault_key_missing` source alone (its blocking notice
    is the only mail a missing wrap sends)."""
    from apps.attention import alerts

    monkeypatch.setattr(alerts, "SOURCES", ["apps.agents.alerts_vault_key"])
    monkeypatch.setattr(alerts, "send_to_user", lambda *a, **k: False)
    alerts.tick(timezone.now())


def test_a_wrap_wait_its_own_person_can_end_is_told_to_them_not_the_owner(fleet, mailoutbox, monkeypatch):
    """Its person holds a vault key, so only they act (Confirm access): the refusal tells
    the session how, and the one alert links them straight to the machine's row."""
    from apps.attention.models import Alert

    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    res = _resolve(fleet)
    assert res.status_code == 409 and "Confirm access" in res.json()["detail"]
    row = AgentCredentialAlert.objects.get()
    assert row.context["route"] == "person" and row.context["device_key"] == str(fleet.device.pk)
    assert row.notified == {"unified": "vault_key_missing"} and not mailoutbox
    alert = Alert.objects.get(kind="vault_key_missing")
    assert alert.title == "Let box run Eva"  # jj manages eva's vault: his row says Give access
    assert alert.url == f"/settings?device_key={fleet.device.pk}#your-runners"
    _unified_tick(monkeypatch)
    (msg,) = mailoutbox
    assert msg.to == [fleet.user.email]
    assert "Give access" in msg.body and f"device_key={fleet.device.pk}" in msg.body


def test_an_endorsed_machine_waits_for_a_keeper_and_nobody_is_emailed(fleet, mailoutbox):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    _endorse(fleet)
    res = _resolve(fleet)
    assert res.status_code == 409 and "keeper" in res.json()["detail"]
    assert not AgentCredentialAlert.objects.exists() and not mailoutbox


def test_a_keeper_that_sits_on_an_endorsed_machine_reaches_the_owner(fleet, mailoutbox, monkeypatch):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    _endorse(fleet, age=zk.KEEPER_GRACE * 2)
    assert _resolve(fleet).status_code == 409
    alert = AgentCredentialAlert.objects.get()
    assert alert.context["route"] == "admin"
    _unified_tick(monkeypatch)
    (msg,) = mailoutbox
    assert msg.to == [fleet.user.email]
    assert "Let box run Eva" in msg.body and "security#cred-device-keys" in msg.body


def test_a_machine_whose_person_has_no_vault_key_reaches_the_owner(fleet, mailoutbox, monkeypatch):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    UserVaultKeyset.objects.filter(user=fleet.user).delete()
    res = _resolve(fleet)
    assert res.status_code == 409 and "an admin" in res.json()["detail"]
    assert AgentCredentialAlert.objects.get().context["route"] == "admin"
    assert not mailoutbox
    _unified_tick(monkeypatch)
    assert len(mailoutbox) == 1


# ---- values, grants ---------------------------------------------------------------------------

def test_values_put_checks_kv_and_shape(fleet):
    assert _enable(fleet).status_code == 200
    vals = zk_values(fleet, {"new-ref": "nv"})
    res = fleet.client.put(f"{ZK}/values", data={"kv": 2, "values": vals}, content_type="application/json")
    assert res.status_code == 409 and res.json()["error"] == "zk_kv_mismatch"
    res = fleet.client.put(f"{ZK}/values", data={"kv": 1, "values": [{"name": "x", "value_zk": "plain"}]},
                           content_type="application/json")
    assert res.status_code == 422
    res = fleet.client.put(f"{ZK}/values", data={"kv": 1, "values": vals}, content_type="application/json")
    assert res.status_code == 200 and res.json() == {"kv": 1, "names": ["new-ref"]}
    assert AgentCredential.objects.get(name="new-ref").value_zk == vals[0]["value_zk"]


def test_storing_a_value_declares_its_name(fleet):
    assert _enable(fleet).status_code == 200
    vals = zk_values(fleet, {"BAILEY_GH_APP_ID": "12345"})
    res = fleet.client.put(f"{ZK}/values", data={"kv": 1, "values": vals}, content_type="application/json")
    assert res.status_code == 200
    fleet.agent.refresh_from_db()
    assert fleet.agent.runtime_secrets == ["CANOPY_WEB_PAT", "kindora", "BAILEY_GH_APP_ID"]
    # Writing it again adds nothing.
    fleet.client.put(f"{ZK}/values", data={"kv": 1, "values": vals}, content_type="application/json")
    fleet.agent.refresh_from_db()
    assert fleet.agent.runtime_secrets.count("BAILEY_GH_APP_ID") == 1


def test_before_enable_every_eligible_principal_is_pending(fleet):
    _keyless(fleet)
    state = fleet.client.get(ZK).json()
    assert sorted((p["kind"], p["target"]) for p in state["pending"]) == sorted(
        [("device", str(fleet.device.pk)), ("member", str(fleet.user.pk))])



def test_grant_pending_devices_and_members(fleet):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    other = get_user_model().objects.create_user(username="o", email="o@dimagi.com")
    ms = WorkspaceMembership.objects.create(workspace=fleet.ws, user=other, role=WorkspaceMembership.VIEWER)
    o_priv, _ = _make_keyset(other, _add_passkey(other, "o-cred").credential_id)
    # A viewer has no full access to the agent, so is not a member of its vault:
    # not pending, and not grantable.
    state = fleet.client.get(ZK).json()
    assert [(p["kind"], p["target"]) for p in state["pending"]] == [("device", str(fleet.device.pk))]
    assert state["pending"][0]["public_jwk"] == ref.jwk(fleet.ecdh.public_key())
    assert state["pending"][0]["ecdh_jkt"] == fleet.device.ecdh_jkt
    res = fleet.client.post(f"{ZK}/wraps", data={"kv": 1, "wraps": [
        member_wrap(fleet, user=other, pub=o_priv.public_key())]}, content_type="application/json")
    assert res.status_code == 422 and res.json()["error"] == "zk_invalid_target"
    # An editor has full access, so the agent's vault link makes them a member.
    ms.role = WorkspaceMembership.EDITOR
    ms.save()
    assert len(fleet.client.get(ZK).json()["pending"]) == 2
    res = fleet.client.post(f"{ZK}/wraps", data={"kv": 1, "wraps": [
        device_wrap(fleet), member_wrap(fleet, user=other, pub=o_priv.public_key())]},
        content_type="application/json")
    assert res.status_code == 200, res.content
    assert res.json()["pending"] == []
    assert _resolve(fleet).status_code == 200
    # Granting again replaces, never duplicates.
    fleet.client.post(f"{ZK}/wraps", data={"kv": 1, "wraps": [device_wrap(fleet)]},
                      content_type="application/json")
    assert AgentVaultWrap.objects.filter(kind="device").count() == 1


def test_wraps_post_refuses_recovery_and_a_stale_kv(fleet):
    assert _enable(fleet).status_code == 200
    res = fleet.client.post(f"{ZK}/wraps", data={"kv": 1, "wraps": [recovery_wrap(fleet)]},
                            content_type="application/json")
    assert res.status_code == 422
    res = fleet.client.post(f"{ZK}/wraps", data={"kv": 3, "wraps": [device_wrap(fleet)]},
                            content_type="application/json")
    assert res.status_code == 409


def test_state_values_are_ciphertext_and_read_logged(fleet):
    assert _enable(fleet).status_code == 200
    body = fleet.client.get(f"{ZK}?values=true").json()
    assert set(body["values"]) == set(PLAIN) and all(v.startswith("zk1:") for v in body["values"].values())
    assert set(AgentCredentialRead.objects.filter(via="zk-state").values_list("name", flat=True)) == set(PLAIN)


def test_converting_reads_only_the_locked_values(fleet):
    # Converting re-encrypts the values sealed to recipients; the other values are not
    # sent to it, and no read of them is recorded.
    assert _enable(fleet).status_code == 200
    AgentCredential.objects.filter(agent=fleet.agent, name="kindora").update(value_zk="zks1:sealed")
    body = fleet.client.get(f"{ZK}?values=true&sealed_only=true").json()
    assert body["values"] == {"kindora": "zks1:sealed"}
    assert list(AgentCredentialRead.objects.filter(via="zk-state").values_list("name", flat=True)) == ["kindora"]


# ---- rotate ------------------------------------------------------------------------------------

def _rotate(f, wraps, values=None, new_kv=2, vk=None):
    vk = vk or os.urandom(32)
    return f.client.post(f"{ZK}/rotate", data={
        "new_kv": new_kv, "wraps": wraps,
        "values": values if values is not None else zk_values(f, PLAIN, kv=new_kv, vk=vk)},
        content_type="application/json")


def test_rotate_replaces_every_wrap_and_value(fleet):
    assert _enable(fleet).status_code == 200
    vk2 = os.urandom(32)
    wraps = [member_wrap(fleet, kv=2, vk=vk2), device_wrap(fleet, kv=2, vk=vk2), recovery_wrap(fleet, kv=2, vk=vk2)]
    res = _rotate(fleet, wraps, values=zk_values(fleet, PLAIN, kv=2, vk=vk2))
    assert res.status_code == 200, res.content
    assert res.json()["kv"] == 2
    assert set(AgentVaultWrap.objects.values_list("kv", flat=True)) == {2}
    assert set(AgentCredential.objects.values_list("kv", flat=True)) == {2}
    body = _resolve(fleet).json()
    vk = ref.unwrap_ecdh_es(body["wrap"], fleet.ecdh, ref.device_info(_aid(fleet), 2, fleet.device.ecdh_jkt))
    assert vk == vk2 and ref.decrypt_value(vk, _aid(fleet), "kindora", 2, body["values"]["kindora"]) == "kin-value"


def test_rotate_needs_the_next_kv_and_every_remaining_target(fleet):
    assert _enable(fleet).status_code == 200
    res = _rotate(fleet, [member_wrap(fleet, kv=3), device_wrap(fleet, kv=3), recovery_wrap(fleet, kv=3)],
                  new_kv=3)
    assert res.status_code == 409 and res.json()["error"] == "zk_kv_mismatch"
    res = _rotate(fleet, [member_wrap(fleet, kv=2), recovery_wrap(fleet, kv=2)])
    assert res.status_code == 422 and res.json()["error"] == "zk_rewrap_required"
    assert str(fleet.device.pk) in res.json()["detail"]
    res = _rotate(fleet, [member_wrap(fleet, kv=2), device_wrap(fleet, kv=2)])
    assert res.json()["error"] == "zk_recovery_required"


def test_rotate_after_revoking_a_device_leaves_it_out(fleet):
    assert _enable(fleet).status_code == 200
    fleet.client.delete(f"/api/runner-device-keys/{fleet.device.pk}")
    state = fleet.client.get(ZK).json()
    assert state["rotation_recommended"] is True
    assert [w["current"] for w in state["wraps"] if w["kind"] == "device"] == [False]
    res = _rotate(fleet, [member_wrap(fleet, kv=2), recovery_wrap(fleet, kv=2)])
    assert res.status_code == 200, res.content
    assert not AgentVaultWrap.objects.filter(kind="device").exists()
    assert res.json()["rotation_recommended"] is False


# ---- device-key enrollment with an ECDH key ------------------------------------------------------

def test_enrollment_records_the_ecdh_key_and_its_thumbprint(fleet):
    assert fleet.device.ecdh_public_jwk == ref.jwk(fleet.ecdh.public_key())
    assert fleet.device.ecdh_jkt == ref.jkt(fleet.ecdh.public_key())
    # The reference's jkt over the vector key matches canopy-web's thumbprint.
    from apps.harness import device_keys

    assert device_keys.thumbprint(VECTORS["inputs"]["device_pub_jwk"]) == VECTORS["inputs"]["device_jkt"]


def test_a_new_ecdh_key_waits_for_approval_but_the_key_stays_active(fleet):
    """A new ECDH key must not cut the box's sign-in (the box would go offline
    for every agent): only the ECDH key waits."""
    assert _enable(fleet).status_code == 200
    same = _register(fleet, fleet.sign, fleet.ecdh)
    assert same.status == RunnerDeviceKey.ACTIVE and same.ecdh_ready  # re-posting changes nothing
    new_ecdh = ec.generate_private_key(ec.SECP256R1())
    key = _register(fleet, fleet.sign, new_ecdh)
    assert key.pk == fleet.device.pk and key.status == RunnerDeviceKey.ACTIVE
    assert key.ecdh_jkt == ref.jkt(new_ecdh.public_key()) and key.ecdh_waiting and not key.ecdh_ready
    row = Client().get(f"/api/runner-device-keys/?runner={fleet.runner.pk}",
                       HTTP_AUTHORIZATION=f"Bearer {fleet.pat}").json()[0]
    assert row["status"] == "active" and row["ecdh_waiting"] is True and row["reapproval"] is False
    assert row["zk_pending_agents"] == ["eva"]  # approving will also give it access
    assert not AgentVaultWrap.objects.filter(kind="device").exists()
    # Nothing can be wrapped to the unapproved ECDH key.
    from apps.agents.credentials import zk

    assert zk.eligible_device_keys(_agent(fleet)) == []
    res = fleet.client.post(f"/api/runner-device-keys/{key.pk}/approve")
    assert res.status_code == 200 and res.json()["zk_pending_agents"] == ["eva"]
    assert res.json()["ecdh_waiting"] is False
    key.refresh_from_db()
    assert key.ecdh_ready and key.ecdh_approved_by_id is not None
    assert [k.pk for k in zk.eligible_device_keys(_agent(fleet))] == [key.pk]


def test_approving_a_new_key_approves_its_ecdh_key_too(fleet):
    key = _register(fleet, ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1()))
    assert key.status == RunnerDeviceKey.PENDING and not key.ecdh_ready and not key.ecdh_waiting
    assert fleet.client.post(f"/api/runner-device-keys/{key.pk}/approve").status_code == 200
    key.refresh_from_db()
    assert key.status == RunnerDeviceKey.ACTIVE and key.ecdh_ready


def test_the_key_list_says_which_machine_what_it_can_open_and_where_its_key_lives(fleet):
    """Settings > Your runners reads "box — AWS server · key held by AWS · can
    open Eva" from these fields."""
    def row():
        return fleet.client.get("/api/runner-device-keys/").json()[0]

    _keyless(fleet)
    assert row()["can_open"] == [{"slug": "eva", "name": "Eva"}]  # no vault key yet: sealed to it as values arrive
    assert row()["runner_kind"] == "cloud" and row()["runner_host"] == ""
    assert _enable(fleet).status_code == 200
    assert row()["can_open"] == [{"slug": "eva", "name": "Eva"}]

    def post(ecdh, store):
        body = {"runner": str(fleet.runner.pk), "public_jwk": _jwk(fleet.sign), "kind": "secure-enclave",
                "label": "mbp", "ecdh_public_jwk": ref.jwk(ecdh.public_key()), "ecdh_store": store}
        res = Client().post("/api/runner-device-keys/", data=body, content_type="application/json",
                            HTTP_AUTHORIZATION=f"Bearer {fleet.pat}")
        assert res.status_code == 200, res.content
        return RunnerDeviceKey.objects.get(pk=fleet.device.pk)

    assert post(fleet.ecdh, "secure-enclave").ecdh_store == "secure-enclave"  # said with the same key
    assert post(fleet.ecdh, "bogus").ecdh_store == "secure-enclave"  # an unknown word is ignored
    assert row()["ecdh_store"] == "secure-enclave" and row()["can_open"] == [{"slug": "eva", "name": "Eva"}]
    # A new ECDH key that says nothing of where it lives does not inherit the old label —
    # and, waiting for approval, it can open nothing.
    key = post(ec.generate_private_key(ec.SECP256R1()), "")
    assert key.ecdh_store == "" and key.ecdh_waiting
    assert row()["can_open"] == []


def test_an_aws_iam_key_with_a_new_ecdh_key_stays_active_and_its_ecdh_key_waits(fleet, monkeypatch):
    from apps.harness import aws_iam_proof

    role = "arn:aws:iam::123456789012:role/canopy-runner"
    monkeypatch.setattr(aws_iam_proof, "verify", lambda proof, request: role)

    def enroll(ecdh):
        return Client().post("/api/runner-device-keys/", data={
            "runner": str(fleet.runner.pk), "kind": "aws-iam", "role_arn": role, "proof": "p",
            "ecdh_public_jwk": ref.jwk(ecdh.public_key())},
            content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {fleet.pat}")

    first = enroll(ec.generate_private_key(ec.SECP256R1()))
    assert first.status_code == 201 and first.json()["ecdh_jkt"]
    fleet.client.post(f"/api/runner-device-keys/{first.json()['id']}/approve")
    again = enroll(ec.generate_private_key(ec.SECP256R1()))
    assert again.status_code == 200 and again.json()["status"] == "active"
    assert RunnerDeviceKey.objects.get(pk=first.json()["id"]).ecdh_waiting


def test_enrollment_refuses_a_bad_ecdh_key(fleet):
    res = Client().post("/api/runner-device-keys/", data={
        "runner": str(fleet.runner.pk), "public_jwk": _jwk(ec.generate_private_key(ec.SECP256R1())),
        "kind": "software", "ecdh_public_jwk": {"kty": "OKP", "crv": "X25519", "x": "abc"}},
        content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {fleet.pat}")
    assert res.status_code == 422


# ==== values sealed to recipients (zks1, §6), born-ZK (kv 0), converting them
# compare-and-swap, and approve = wrap ==========================================


def _agent(f) -> Agent:
    return Agent.objects.get(pk=f.agent.pk)


def _stored(name: str) -> str:
    return AgentCredential.objects.get(name=name).value_zk


def test_shape_check_accepts_the_vector_and_refuses_variants():
    good = VECTORS["outputs"]["sealed_value"]
    zk_seal.check_sealed_value(good)
    for bad in ("zk1:abc", "zks1:" + ref.b64u(b"not json"), "zks1:" + ref.b64u(b'{"kv":1,"r":[]}')):
        with pytest.raises(zk.ZkError):
            zk_seal.check_sealed_value(bad)


def test_server_seal_opens_with_the_reference_for_device_and_member(fleet):
    assert _enable(fleet).status_code == 200
    stored = _plant_sealed(fleet, "gog-token", '{"t":1}')
    assert stored.startswith("zks1:")
    assert ref.open_sealed_value(stored, _aid(fleet), "gog-token", "device", fleet.device.ecdh_jkt,
                                 fleet.ecdh) == '{"t":1}'
    assert ref.open_sealed_value(stored, _aid(fleet), "gog-token", "member", str(fleet.user.pk),
                                 fleet.member_priv) == '{"t":1}'


def test_resolve_hands_a_sealed_value_to_a_device_without_a_wrap(fleet):
    Agent.objects.filter(pk=fleet.agent.pk).update(runtime_secrets=["CANOPY_WEB_PAT", "kindora", "gog-token"])
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    _plant_sealed(fleet, "gog-token", "tok")
    # Only sealed values asked for: no vault key needed, no 409.
    res = _resolve(fleet, refs="gog-token")
    assert res.status_code == 200, res.content
    body = res.json()
    assert body["wrap"] is None and body["kv"] == 1
    assert ref.open_sealed_value(body["values"]["gog-token"], _aid(fleet), "gog-token", "device",
                                 fleet.device.ecdh_jkt, fleet.ecdh) == "tok"
    # A zk1 value still needs the wrap it lacks.
    assert _resolve(fleet).status_code == 409


def test_state_names_locked_values_and_converting_them_is_compare_and_swap(fleet):
    assert _enable(fleet).status_code == 200
    _plant_sealed(fleet, "CANOPY_WEB_PAT", "minted")
    state = fleet.client.get(f"{ZK}?values=true").json()
    assert state["sealed"] == ["CANOPY_WEB_PAT"]
    read = state["values"]["CANOPY_WEB_PAT"]
    converted = zk_values(fleet, {"CANOPY_WEB_PAT": "minted"})[0]
    stale = {**converted, "expect": hashlib.sha256(b"something else").hexdigest()}
    res = fleet.client.put(f"{ZK}/values", data={"kv": 1, "values": [stale]}, content_type="application/json")
    assert res.status_code == 409 and res.json()["error"] == "zk_value_changed"
    assert _stored("CANOPY_WEB_PAT") == read
    ok = {**converted, "expect": vault_engine.value_digest(read)}
    res = fleet.client.put(f"{ZK}/values", data={"kv": 1, "values": [ok]}, content_type="application/json")
    assert res.status_code == 200, res.content
    assert _stored("CANOPY_WEB_PAT").startswith("zk1:")
    assert fleet.client.get(ZK).json()["sealed"] == []


def test_expect_empty_means_no_value_stored(fleet):
    assert _enable(fleet).status_code == 200
    new = {**zk_values(fleet, {"brand-new": "v"})[0], "expect": ""}
    assert fleet.client.put(f"{ZK}/values", data={"kv": 1, "values": [new]},
                            content_type="application/json").status_code == 200
    again = {**zk_values(fleet, {"brand-new": "v2"})[0], "expect": ""}
    res = fleet.client.put(f"{ZK}/values", data={"kv": 1, "values": [again]}, content_type="application/json")
    assert res.status_code == 409 and res.json()["error"] == "zk_value_changed"


def test_the_locked_list_names_each_value_by_who_can_open_it(fleet):
    assert _enable(fleet).status_code == 200
    locked = lambda: fleet.client.get("/api/vault-grants/locked").json()["vaults"]  # noqa: E731
    assert locked() == []
    _plant_sealed(fleet, "CANOPY_WEB_PAT", "minted")
    agent = _agent(fleet)
    only_box = zk_seal.seal_for_readers("x", agent_id=str(agent.pk), name="OLD_TOKEN", kv=1,
                                        devices=[fleet.device], keysets=[])
    AgentCredential.objects.create(agent=agent, name="OLD_TOKEN", value_zk=only_box, kv=1)
    [row] = locked()
    assert row == {"vault_id": row["vault_id"], "workspace": "connect", "agent": "eva", "kv": 1,
                   "yours": ["CANOPY_WEB_PAT"], "others": [], "others_can": [], "machines_only": ["OLD_TOKEN"],
                   "can_convert": True, "reason": ""}
    # Re-locked under the vault key, it leaves the list; set again, so does the machines-only one.
    read = _stored("CANOPY_WEB_PAT")
    body = {"kv": 1, "values": [{**zk_values(fleet, {"CANOPY_WEB_PAT": "minted"})[0],
                                 "expect": vault_engine.value_digest(read)},
                                *zk_values(fleet, {"OLD_TOKEN": "y"})]}
    assert fleet.client.put(f"{ZK}/values", data=body, content_type="application/json").status_code == 200
    assert locked() == []


def test_enable_and_rotate_refuse_a_value_left_locked(fleet):
    assert _enable(fleet).status_code == 200
    _plant_sealed(fleet, "CANOPY_WEB_PAT", "minted")
    body = {"new_kv": 2, "wraps": [member_wrap(fleet, kv=2), device_wrap(fleet, kv=2), recovery_wrap(fleet, kv=2)],
            "values": [{"name": "CANOPY_WEB_PAT", "value_zk": _stored("CANOPY_WEB_PAT")},
                       *zk_values(fleet, {"kindora": "kin-value"}, kv=2)]}
    res = fleet.client.post(f"{ZK}/rotate", data=body, content_type="application/json")
    assert res.status_code == 422


def test_sealing_with_nobody_to_read_it_is_refused(fleet):
    agent = _agent(fleet)
    Agent.objects.filter(pk=agent.pk).update(zk_kv=0)
    RunnerDeviceKey.objects.all().delete()
    UserVaultKeyset.objects.all().delete()
    with pytest.raises(zk.ZkError) as exc:
        services.set_agent_credentials(_agent(fleet), {"gog-token": "t"})
    assert exc.value.code == "zk_no_recipients"


# ---- born zero-knowledge (kv 0) ------------------------------------------------------

def _upsert(slug, ws, owner):
    return services.upsert_agent(SimpleNamespace(slug=slug, name=slug, description="", persona="", email="",
                                                 avatar_url=""), workspace=ws, owner=owner)


def test_every_new_agent_is_born_zk_with_or_without_a_vault_key(fleet):
    born = _upsert("newbie", fleet.ws, fleet.user)
    assert born.zk_kv == 0
    other = get_user_model().objects.create_user(username="nokey", email="nokey@dimagi.com")
    nokey = _upsert("plain", fleet.ws, other)
    assert nokey.zk_kv == 0
    # An existing agent's vault key is never touched by an upsert.
    assert _enable(fleet).status_code == 200
    _upsert("eva", fleet.ws, fleet.user)
    assert _agent(fleet).zk_kv == 1


def test_kv0_seals_every_write_then_enable_creates_the_vault_key(fleet):
    Agent.objects.filter(pk=fleet.agent.pk).update(zk_kv=0)
    AgentCredential.objects.all().delete()
    # A plain write (the canopy CLI's custodial import) is sealed, not refused.
    res = fleet.client.put("/api/agents/eva/credentials", data={"values": {"kindora": "kin"}},
                           content_type="application/json")
    assert res.status_code == 200, res.content
    stored = _stored("kindora")
    assert stored.startswith("zks1:") and AgentCredential.objects.get(name="kindora").kv == 0
    # A zk1 value cannot exist yet; a zks1 one from a browser can.
    res = fleet.client.put(f"{ZK}/values", data={"kv": 0, "values": zk_values(fleet, {"x": "y"}, kv=0)},
                           content_type="application/json")
    assert res.status_code == 409 and res.json()["error"] == "zk_no_vault_key"
    assert fleet.client.get(ZK).json()["sealed"] == ["kindora"]
    # A device proves itself and reads it with its own key — no wrap exists at kv 0.
    body = _resolve(fleet).json()
    assert body["wrap"] is None and body["kv"] == 0
    plain = ref.open_sealed_value(body["values"]["kindora"], _aid(fleet), "kindora", "member",
                                  str(fleet.user.pk), fleet.member_priv)
    assert plain == "kin"
    # The owner creates the vault key: every value re-encrypted as zk1.
    res = _enable(fleet, values=zk_values(fleet, {"kindora": plain}))
    assert res.status_code == 200, res.content
    agent = _agent(fleet)
    assert agent.zk_kv == 1 and _stored("kindora").startswith("zk1:")


# ---- canopy-pat rotation on a ZK agent -------------------------------------------------

def test_pat_rotation_seals_the_new_token_and_retires_the_one_it_minted(fleet):
    login = get_user_model().objects.create_user(username="eva@dimagi-ai.com", email="eva@dimagi-ai.com")
    WorkspaceMembership.objects.create(workspace=fleet.ws, user=login, role=WorkspaceMembership.EDITOR)
    Agent.objects.filter(pk=fleet.agent.pk).update(user=login)
    assert _enable(fleet).status_code == 200
    assert pat_rotation.enable_refusal(_agent(fleet), fleet.user) is None
    first = _rotated(fleet)
    assert first.status == AgentPatRotation.ROTATED and first.old_token is None
    # Approving wrote it under the vault key (zk1), so every holder of the key reads it.
    stored = _stored("CANOPY_WEB_PAT")
    assert stored.startswith("zk1:")
    raw = ref.decrypt_value(fleet.vk, _aid(fleet), "CANOPY_WEB_PAT", 1, stored)
    assert hashlib.sha256(raw.encode()).hexdigest() == first.new_token.token_hash
    second = _rotated(fleet)
    assert second.old_token_id == first.new_token_id and second.revoke_after is not None
    assert PersonalToken.objects.filter(user=login, revoked_at__isnull=True).count() == 2


def _rotated(fleet):
    """Rotate now and approve it as the owner's browser does: each sealed value opened with their key
    and written under the vault key."""
    from apps.agents.models import AgentCredentialChange
    from tests.fixtures.passkey_confirm import approve_approval

    row = pat_rotation.rotate(_agent(fleet), trigger="manual", actor=fleet.user)
    assert row.status == AgentPatRotation.PENDING
    change = AgentCredentialChange.objects.get(agent=fleet.agent, status="pending")
    values = [{"name": n, "value_zk": ref.encrypt_value(
        fleet.vk, _aid(fleet), n, change.kv,
        ref.open_sealed_value(v, _aid(fleet), n, "member", str(fleet.user.pk), fleet.member_priv), os.urandom(12))}
        for n, v in change.sealed.items()]
    res = approve_approval(fleet.user, change.approval_id, attachment={"kv": change.kv, "values": values})
    assert res.status_code == 200 and res.json()["status"] == "done", res.content
    row.refresh_from_db()
    return row


# ---- approve = wrap ---------------------------------------------------------------------

def test_a_pending_keys_listing_names_the_zk_agents_approving_it_will_need(fleet):
    assert _enable(fleet).status_code == 200
    sign, ecdh = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    key = _register(fleet, sign, ecdh)
    rows = {r["id"]: r for r in fleet.client.get("/api/runner-device-keys/").json()}
    assert rows[str(key.pk)]["status"] == "pending"
    assert rows[str(key.pk)]["zk_pending_agents"] == ["eva"]
    # The already-wrapped active key needs nothing.
    assert rows[str(fleet.device.pk)]["zk_pending_agents"] == []
    # An agent with no vault key yet and nothing stored has nothing to grant.
    Agent.objects.filter(pk=fleet.agent.pk).update(zk_kv=0)
    AgentCredential.objects.filter(agent=fleet.agent).delete()
    rows = {r["id"]: r for r in fleet.client.get("/api/runner-device-keys/").json()}
    assert rows[str(key.pk)]["zk_pending_agents"] == []


def test_an_approved_key_that_came_to_serve_an_agent_since_offers_give_access(fleet):
    """A machine approved before it served the agent (made private later, a new
    license) is not pending, yet waits on the agent: its row still lists it, so
    Settings offers "Give access" — on both the account and the agent's listing."""
    assert _enable(fleet).status_code == 200
    sign, ecdh = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    key = _register(fleet, sign, ecdh)
    RunnerDeviceKey.objects.filter(pk=key.pk).update(status=RunnerDeviceKey.ACTIVE, approved_at=timezone.now(),
                                                    ecdh_approved_at=timezone.now())
    rows = {r["id"]: r for r in fleet.client.get("/api/runner-device-keys/").json()}
    assert (rows[str(key.pk)]["status"], rows[str(key.pk)]["ecdh_waiting"]) == ("active", False)
    assert rows[str(key.pk)]["zk_pending_agents"] == ["eva"]
    assert rows[str(key.pk)]["can_open"] == []
    assert rows[str(fleet.device.pk)]["zk_pending_agents"] == []  # already wrapped
    on_agent = {r["id"]: r for r in fleet.client.get("/api/agents/eva/device-keys").json()}
    assert on_agent[str(key.pk)]["zk_pending_agents"] == ["eva"]
    # The agent's setup step links straight to that machine's row, where one touch lets it in.
    from apps.agents.setup import _vault
    step = _vault(_agent(fleet), "/w/x/agents/eva/settings")
    assert step["href"] == f"/settings?device_key={key.pk}#your-runners"
    assert step["action"] == f"Let {key.runner.name} in"


def test_approving_a_key_covers_a_born_agent_whose_sealed_values_it_cannot_read(fleet):
    """kv 0: values sealed before this key existed are listed, so the approval
    touch creates the vault key; a value already sealed to the key is not."""
    sign, ecdh = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    key = _register(fleet, sign, ecdh)
    Agent.objects.filter(pk=fleet.agent.pk).update(zk_kv=0)
    AgentCredential.objects.filter(agent=fleet.agent).delete()
    old = zk_seal.seal_to("v", agent_id=str(fleet.agent.pk), name="kindora", kv=0,
                          recipients=[("device", fleet.device.ecdh_jkt, fleet.device.ecdh_public_jwk)])
    AgentCredential.objects.create(agent=fleet.agent, name="kindora", value_zk=old)
    rows = {r["id"]: r for r in fleet.client.get("/api/runner-device-keys/").json()}
    assert rows[str(key.pk)]["zk_pending_agents"] == ["eva"]
    assert rows[str(fleet.device.pk)]["zk_pending_agents"] == []  # it can already read it


# ---- telling vault-key holders a target is waiting (zk_notify) --------------------------

def _sweep(capture, now):
    """One sweep, then the blocking fan-out — which never sends a `vault_grant_waiting`
    summary: each is handed to its person and emailed on commit, once."""
    from apps.agents.credentials import zk_notify
    from apps.attention import alerts

    with capture(execute=True):
        told = zk_notify.sweep(now)
    alerts.notify_new_blocking(now)
    return told


def _grant_alerts():
    from apps.attention.models import Alert

    return list(Alert.objects.filter(kind="vault_grant_waiting").order_by("pk"))


def test_a_pending_device_notifies_each_holder_once_after_the_grace_then_clears(fleet, mailoutbox, django_capture_on_commit_callbacks):
    from apps.agents.credentials import zk_notify
    from apps.agents.models import ZkGrantNotice

    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    t0 = timezone.now()
    # Inside the grace: an Approve usually grants in the same click — nobody is told.
    assert _sweep(django_capture_on_commit_callbacks, t0) == 0
    assert mailoutbox == []
    notice = ZkGrantNotice.objects.get(agent=fleet.agent)
    assert (notice.kind, notice.target, notice.kv) == ("device", str(fleet.device.pk), 1)
    # Past it: the one holder (jj, member wrap at kv 1) is told, with the deep link.
    assert _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE) == 1
    assert [m.to for m in mailoutbox] == [["jj@dimagi.com"]]
    assert "/agents/eva/settings/security#cred-zk" in mailoutbox[0].body
    assert "box" in mailoutbox[0].subject
    (a,) = _grant_alerts()  # one summary for the holder, no mail of zk_notify's own
    assert a.status == "open" and a.url.endswith("/agents/eva/settings/security#cred-zk")
    assert ZkGrantNotice.objects.get(pk=notice.pk).notified["unified"] == "vault_grant_waiting"
    # Once per target.
    assert _sweep(django_capture_on_commit_callbacks, t0 + 2 * zk_notify.GRACE) == 0
    assert len(mailoutbox) == 1
    # Granted: the notice closes.
    fleet.client.post(f"{ZK}/wraps", data={"kv": 1, "wraps": [device_wrap(fleet)]},
                      content_type="application/json")
    _sweep(django_capture_on_commit_callbacks, t0 + 3 * zk_notify.GRACE)
    notice.refresh_from_db()
    assert notice.cleared_at is not None
    from apps.attention import alerts

    alerts.tick(t0 + 3 * zk_notify.GRACE)  # the closed wait resolves its alert
    (a,) = _grant_alerts()
    assert a.status == "resolved"


def test_a_wait_emailed_before_the_alert_existed_is_not_told_again(fleet, mailoutbox,
                                                                   django_capture_on_commit_callbacks):
    """A row zk_notify mailed itself (no `unified`) is never raised: its holders were told."""
    from apps.agents import alerts_vault_grant as src
    from apps.agents.credentials import zk_notify
    from apps.agents.models import ZkGrantNotice

    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    t0 = timezone.now()
    zk_notify.sweep(t0)
    ZkGrantNotice.objects.update(notified_at=t0, notified={"emailed": ["jj@dimagi.com"], "pushed": 1})
    assert src.reconcile(t0) == []
    _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE)
    assert _grant_alerts() == [] and mailoutbox == []


def test_only_a_holder_may_grant_or_dismiss_a_wait(fleet, django_capture_on_commit_callbacks):
    from apps.agents import alerts_vault_grant as src
    from apps.agents.credentials import zk_notify

    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    t0 = timezone.now()
    zk_notify.sweep(t0)
    _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE)
    (a,) = _grant_alerts()
    assert [x.id for x in src.actions(a, fleet.user)] == ["grant", "dismiss"]
    other = get_user_model().objects.create_user(username="o2", email="o2@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet.ws, user=other, role=WorkspaceMembership.EDITOR)
    assert src.actions(a, other) == []
    assert len(src.reconcile(t0 + 2 * zk_notify.GRACE)) == 1  # one summary per holder, every tick


def test_a_device_granted_within_the_grace_is_never_mentioned(fleet, mailoutbox, django_capture_on_commit_callbacks):
    from apps.agents.credentials import zk_notify

    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    t0 = timezone.now()
    _sweep(django_capture_on_commit_callbacks, t0)
    fleet.client.post(f"{ZK}/wraps", data={"kv": 1, "wraps": [device_wrap(fleet)]},
                      content_type="application/json")
    assert _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE) == 0
    assert mailoutbox == []


def test_a_new_admin_with_a_keyset_is_a_target_and_only_holders_are_told(fleet, mailoutbox, django_capture_on_commit_callbacks):
    from apps.agents.credentials import zk_notify

    assert _enable(fleet).status_code == 200  # device wrapped too: nothing pending
    other = get_user_model().objects.create_user(username="o", email="o@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet.ws, user=other, role=WorkspaceMembership.EDITOR)
    _make_keyset(other, _add_passkey(other, "o-cred").credential_id)
    AgentAdmin.objects.create(agent=fleet.agent, user=other, granted_by=fleet.user)
    t0 = timezone.now()
    _sweep(django_capture_on_commit_callbacks, t0)
    assert _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE) == 1
    assert [m.to for m in mailoutbox] == [["jj@dimagi.com"]]  # not the new admin: they hold nothing yet
    assert "o@dimagi.com" in mailoutbox[0].body


def test_custodial_agents_are_not_swept(fleet, mailoutbox):
    from apps.agents.credentials import zk_notify
    from apps.agents.models import ZkGrantNotice

    assert zk_notify.sweep(timezone.now() + zk_notify.GRACE) == 0
    assert not ZkGrantNotice.objects.exists()


def test_the_heartbeat_sweep_is_throttled_and_never_raises(fleet, monkeypatch):
    from apps.agents.credentials import zk_notify

    calls = []
    monkeypatch.setattr(zk_notify, "sweep", lambda now=None: calls.append(now) or 0)
    zk_notify.maybe_sweep()
    zk_notify.maybe_sweep()
    assert len(calls) == 1
    cache.clear()
    monkeypatch.setattr(zk_notify, "sweep", lambda now=None: 1 / 0)
    zk_notify.maybe_sweep()  # swallowed


# ---- one recovery code per person (§4c) -------------------------------------------------

def _add_recovery_seal(f, r=None):
    scalar = f.member_priv.private_numbers().private_value.to_bytes(32, "big")
    seal = ref.seal_user_key_recovery(scalar, str(f.user.pk), r or f.recovery, os.urandom(16), os.urandom(12))
    res = f.client.put("/api/vault/keyset", data={"public_jwk": f.keyset.public_jwk,
                                                  "seals": f.keyset.seals + [seal]},
                       content_type="application/json")
    assert res.status_code == 200, res.content
    f.keyset.refresh_from_db()
    return seal


def test_shape_checks_accept_the_person_recovery_seal():
    zk.check_seal(VECTORS["outputs"]["user_key_seal_recovery"])
    with pytest.raises(zk.ZkError):
        zk.check_seal(VECTORS["outputs"]["user_key_seal_recovery"] | {"cred": "x"})


def test_the_person_recovery_code_opens_the_keyset(fleet):
    seal = _add_recovery_seal(fleet)
    code = ref.recovery_code(fleet.recovery)
    scalar = ref.open_user_key_recovery(seal, str(fleet.user.pk), ref.parse_recovery_code(code))
    assert scalar == fleet.member_priv.private_numbers().private_value.to_bytes(32, "big")
    assert [s["alg"] for s in fleet.keyset.seals] == ["prf", "recovery"]


def test_a_keyset_holds_at_most_one_recovery_seal_and_never_only_that(fleet):
    seal = ref.seal_user_key_recovery(b"\0" * 32, str(fleet.user.pk), fleet.recovery, os.urandom(16), os.urandom(12))
    for seals in (fleet.keyset.seals + [seal, seal], [seal]):
        res = fleet.client.put("/api/vault/keyset", data={"public_jwk": fleet.keyset.public_jwk, "seals": seals},
                               content_type="application/json")
        assert res.status_code == 422, res.content


def test_enable_needs_no_agent_recovery_wrap_when_the_member_has_a_recovery_code(fleet):
    _add_recovery_seal(fleet)
    res = _enable(fleet, wraps=[member_wrap(fleet), device_wrap(fleet)])
    assert res.status_code == 200, res.content
    kinds = sorted(AgentVaultWrap.objects.filter(agent=fleet.agent).values_list("kind", flat=True))
    assert kinds == ["device", "member"]


def test_enable_still_needs_a_recovery_without_the_member_recovery_code(fleet):
    res = _enable(fleet, wraps=[device_wrap(fleet)])
    assert res.status_code == 422 and res.json()["error"] == "zk_recovery_required", res.content


def test_rotate_needs_no_agent_recovery_wrap_when_the_member_has_a_recovery_code(fleet):
    _add_recovery_seal(fleet)
    assert _enable(fleet).status_code == 200
    vk2 = os.urandom(32)
    res = _rotate(fleet, [member_wrap(fleet, kv=2, vk=vk2), device_wrap(fleet, kv=2, vk=vk2)], vk=vk2)
    assert res.status_code == 200, res.content


# ---- the canopy-web vault has no custodial mode ---------------------------------------------

def test_disable_is_gone(fleet):
    assert _enable(fleet).status_code == 200
    res = fleet.client.post(f"{ZK}/disable", data={"values": []}, content_type="application/json")
    assert res.status_code in (404, 405)
    assert _agent(fleet).zk_kv == 1


def test_migration_restores_a_key_sent_back_to_pending_by_its_ecdh_key(fleet):
    """0079: an approved key that `_set_ecdh` used to send back to pending signs in
    again; its ECDH key waits. A plainly active key keeps its ECDH approval."""
    import importlib

    from django.apps import apps as django_apps

    forwards = importlib.import_module("apps.harness.migrations.0079_device_key_ecdh_approval").forwards
    bumped = _register(fleet, ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1()))
    RunnerDeviceKey.objects.filter(pk=bumped.pk).update(status=RunnerDeviceKey.PENDING, approved_at=timezone.now())
    fresh = _register(fleet, ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1()))
    RunnerDeviceKey.objects.filter(pk=fleet.device.pk).update(ecdh_approved_at=None)
    forwards(django_apps, None)
    bumped.refresh_from_db(), fresh.refresh_from_db(), fleet.device.refresh_from_db()
    assert bumped.status == RunnerDeviceKey.ACTIVE and bumped.ecdh_waiting
    assert fresh.status == RunnerDeviceKey.PENDING  # never approved: still a new box
    assert fleet.device.ecdh_ready


# ==== an agent in ANOTHER workspace the box is enrolled in ====

def test_a_new_agent_in_another_enrolled_workspace_seals_to_the_box(fleet):
    """Jonathan's runners serve his family's workspace too. A new agent there has no
    runner rows of its own; it follows that workspace's runner order. Its secrets
    must seal to the approved machines that order names — and to nobody else."""
    from apps.harness import device_keys
    from apps.harness.models import WorkspaceRunnerOrder
    from apps.harness.runners import enroll_runner, unenroll_runner

    f = fleet
    family = Workspace.objects.create(slug="family", display_name="Family", created_by=f.user)
    WorkspaceMembership.objects.create(workspace=family, user=f.user, role=WorkspaceMembership.OWNER)
    helper = Agent.objects.create(slug="helper", name="Helper", workspace=family, owner=f.user)
    # Not enrolled there yet: the box is no recipient, whatever the order says.
    assert zk.eligible_device_keys(helper) == []

    # A cloud runner serves one tree (`runners._other_tree`): the family tree is
    # this runner's tree only once it leaves its first one.
    unenroll_runner(f.runner, f.ws.slug)
    enroll_runner(f.runner, "family", by=f.user)
    WorkspaceRunnerOrder.objects.create(workspace=family, runner=f.runner, rank=0)

    assert [k.pk for k in zk.eligible_device_keys(helper)] == [f.device.pk]
    assert ("device", f.device.ecdh_jkt) in {(kind, t) for kind, t, _ in zk_seal.recipients_for(helper)}
    assert "helper" in {a.slug for a in device_keys.agents_served(f.runner)}


# ---- the keeper: a box that holds the vault key passes it on -----------------------------

def _keeper_url(fleet, suffix=""):
    return f"/api/harness/runners/{fleet.runner.pk}/vault-keeper{suffix}"


def _editor_with_a_key(fleet, name="ed"):
    user = get_user_model().objects.create_user(username=name, email=f"{name}@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet.ws, user=user, role=WorkspaceMembership.EDITOR)
    priv, _ = _make_keyset(user, _add_passkey(user, f"{name}-cred").credential_id)
    return user, priv


def test_a_holder_box_is_told_who_waits_and_adds_their_copy(fleet):
    assert _enable(fleet).status_code == 200
    assert fleet.client.get(_keeper_url(fleet)).json() == {"agents": [], "delegated": [], "fleet_vouches": []}  # nobody waiting
    user, priv = _editor_with_a_key(fleet)
    body = fleet.client.get(_keeper_url(fleet)).json()
    [work] = body["agents"]
    assert work["agent"] == "eva" and work["kv"] == 1 and work["device_key"] == str(fleet.device.pk)
    assert [(p["kind"], p["target"]) for p in work["pending"]] == [("member", str(user.pk))]
    res = fleet.client.post(_keeper_url(fleet, "/eva/wraps"), data={"kv": 1, "wraps": [
        member_wrap(fleet, user=user, pub=priv.public_key())]}, content_type="application/json")
    assert res.status_code == 200 and res.json() == {"granted": 1}, res.content
    assert AgentVaultWrap.objects.filter(agent=fleet.agent, kind="member", user=user).exists()
    assert fleet.client.get(_keeper_url(fleet)).json() == {"agents": [], "delegated": [], "fleet_vouches": []}


def test_a_keeper_never_replaces_a_copy(fleet):
    assert _enable(fleet).status_code == 200
    res = fleet.client.post(_keeper_url(fleet, "/eva/wraps"), data={"kv": 1, "wraps": [member_wrap(fleet)]},
                            content_type="application/json")
    assert res.status_code == 409 and res.json()["error"] == "zk_not_pending"


def test_a_box_with_no_copy_is_no_keeper(fleet):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    user, priv = _editor_with_a_key(fleet)
    assert fleet.client.get(_keeper_url(fleet)).json() == {"agents": [], "delegated": [], "fleet_vouches": []}
    res = fleet.client.post(_keeper_url(fleet, "/eva/wraps"), data={"kv": 1, "wraps": [
        member_wrap(fleet, user=user, pub=priv.public_key())]}, content_type="application/json")
    assert res.status_code == 403 and res.json()["error"] == "zk_not_a_holder"

# ---- key copies follow vault membership --

def _leave_the_vault(fleet):
    """Make the fleet's owner (the box's person) NOT a member: someone else manages
    the vault by name, and the vault stops following the agent's access list."""
    from apps.agents.credentials import vault_members

    other = get_user_model().objects.create_user(username="mgr", email="mgr@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet.ws, user=other, role=WorkspaceMembership.VIEWER)
    vault = vault_members.vault_for_agent(fleet.agent)
    vault_members.add_member(vault, other, role="admin", by=fleet.user)
    vault_members.set_agent_link(vault, fleet.agent, linked=False)
    return vault


def test_a_box_whose_person_left_the_vault_reads_nothing(fleet):
    assert _enable(fleet).status_code == 200
    assert _resolve(fleet).status_code == 200
    _leave_the_vault(fleet)
    res = _resolve(fleet)
    assert res.status_code == 403 and res.json()["error"] == "not_a_vault_member"


def test_an_admin_who_left_the_vault_gets_no_ciphertext_though_they_kept_a_copy(fleet):
    # Checked on every read, not swept: their old copy stays in the table, and
    # opens nothing because canopy-web will not hand them the values.
    assert _enable(fleet).status_code == 200
    assert fleet.client.get(f"{ZK}?values=true").status_code == 200
    _leave_the_vault(fleet)
    assert AgentVaultWrap.objects.filter(agent=fleet.agent, kind="member", user=fleet.user).exists()
    res = fleet.client.get(f"{ZK}?values=true")
    assert res.status_code == 403 and res.json()["error"] == "not_a_vault_member"
    assert fleet.client.get(ZK).status_code == 200   # the public state, no ciphertext


def test_a_box_whose_person_left_is_no_keeper_and_nobody_who_left_is_a_holder(fleet):
    from apps.agents.credentials import vault_keeper, zk_notify

    assert _enable(fleet).status_code == 200
    fleet.agent.refresh_from_db()
    assert [w.agent_id for w in vault_keeper._held(fleet.runner)] == [fleet.agent.pk]
    assert zk_notify.holders(fleet.agent) == [fleet.user]
    _leave_the_vault(fleet)
    assert vault_keeper._held(fleet.runner) == []
    assert zk_notify.holders(fleet.agent) == []


def test_an_agent_admin_who_left_the_vault_cannot_rotate_its_key_to_their_own_box(fleet):
    # The owner is still the AGENT's admin; without the vault-admin check they could
    # rotate to a key wrapped for a runner they own, then read every value written after.
    assert _enable(fleet).status_code == 200
    _leave_the_vault(fleet)
    vk2 = os.urandom(32)
    res = _rotate(fleet, [device_wrap(fleet, kv=2, vk=vk2), recovery_wrap(fleet, kv=2, vk=vk2)],
                  values=zk_values(fleet, PLAIN, kv=2, vk=vk2))
    assert res.status_code == 403
    fleet.agent.refresh_from_db()
    assert fleet.agent.zk_kv == 1
    res = fleet.client.put(f"{ZK}/values", data={"kv": 1, "values": []}, content_type="application/json")
    assert res.status_code == 403


def test_coming_back_to_the_vault_opens_it_again_with_the_same_copy(fleet):
    from apps.agents.credentials import vault_members

    assert _enable(fleet).status_code == 200
    vault = _leave_the_vault(fleet)
    assert _resolve(fleet).status_code == 403
    vault_members.set_agent_link(vault, fleet.agent, linked=True)
    assert _resolve(fleet).status_code == 200


# ---- workspace vaults ------

def _ws_vault(fleet, name="Shared"):
    res = fleet.client.post("/api/workspaces/connect/vaults", data={"name": name}, content_type="application/json")
    assert res.status_code == 200, res.content
    return res.json()["vault_id"]


def _ws_wraps(fleet, binding, vk, kv=1):
    dev = {"kind": "device", "target": str(fleet.device.pk), "wrap": ref.wrap_ecdh_es(
        vk, fleet.ecdh.public_key(), ref.device_info(binding, kv, fleet.device.ecdh_jkt),
        ec.generate_private_key(ec.SECP256R1()), os.urandom(12))}
    mem = {"kind": "member", "target": str(fleet.user.pk), "wrap": ref.wrap_ecdh_es(
        vk, fleet.member_priv.public_key(), ref.member_info(binding, kv, str(fleet.user.pk)),
        ec.generate_private_key(ec.SECP256R1()), os.urandom(12))}
    rec = {"kind": "recovery", "target": None,
           "wrap": ref.wrap_recovery(vk, binding, kv, os.urandom(32), os.urandom(16), os.urandom(12))}
    return [mem, dev, rec]


def _ws_enabled(fleet, plain, *, attach=True):
    vid = _ws_vault(fleet)
    if attach:
        assert fleet.client.post(f"/api/vaults/{vid}/attachments", data={"agent": "eva"},
                                 content_type="application/json").status_code == 200
    state = fleet.client.get(f"/api/vaults/{vid}/zk").json()
    binding, vk = state["agent_id"], os.urandom(32)
    values = [{"name": n, "value_zk": ref.encrypt_value(vk, binding, n, 1, v, os.urandom(12))}
              for n, v in plain.items()]
    res = fleet.client.post(f"/api/vaults/{vid}/zk/enable", content_type="application/json",
                            data={"kv": 1, "wraps": _ws_wraps(fleet, binding, vk), "values": values})
    assert res.status_code == 200, res.content
    return vid, binding, vk


def test_a_workspace_vault_starts_with_its_owners_and_attached_users(fleet):
    vid = _ws_vault(fleet)
    body = fleet.client.get(f"/api/vaults/{vid}").json()
    assert body["kv"] == 0 and body["you"] == "owner"
    assert [(m["email"], m["role"], m["sources"]) for m in body["members"]] == [
        ("jj@dimagi.com", "owner", ["workspace_owners:connect"])]
    state = fleet.client.get(f"/api/vaults/{vid}/zk").json()
    assert state["agent_id"] == f"vault:{vid}" and not state["enabled"]
    # Attached to no agent yet: no machine serves it, so only the person is pending.
    assert [p["kind"] for p in state["pending"]] == ["member"]
    fleet.client.post(f"/api/vaults/{vid}/attachments", data={"agent": "eva"}, content_type="application/json")
    kinds = sorted(p["kind"] for p in fleet.client.get(f"/api/vaults/{vid}/zk").json()["pending"])
    assert kinds == ["device", "member"]


def test_a_box_reads_a_workspace_vault_layered_under_its_agent(fleet):
    assert _enable(fleet).status_code == 200
    vid, binding, vk = _ws_enabled(fleet, {"gog-oauth-client": "client-json", "kindora": "shared-kin"})
    body = _resolve(fleet).json()
    [layer] = body["vaults"]
    assert layer["vault_id"] == vid and layer["binding_id"] == binding and layer["kv"] == 1
    got = ref.unwrap_ecdh_es(layer["wrap"], fleet.ecdh, ref.device_info(binding, 1, fleet.device.ecdh_jkt))
    assert got == vk
    assert ref.decrypt_value(vk, binding, "gog-oauth-client", 1, layer["values"]["gog-oauth-client"]) == "client-json"
    # The agent's own values are still its own (the client lets them win a clash).
    assert set(body["values"]) == set(PLAIN)
    names = set(AgentCredentialRead.objects.filter(via__isnull=False).values_list("name", flat=True))
    assert "Shared/gog-oauth-client" in names


def test_a_workspace_vault_serves_only_what_it_is_attached_to(fleet):
    assert _enable(fleet).status_code == 200
    vid, _, _ = _ws_enabled(fleet, {"x": "y"})
    [att] = fleet.client.get(f"/api/vaults/{vid}").json()["attachments"]
    res = fleet.client.delete(f"/api/vaults/{vid}/attachments/{att['id']}")
    assert res.status_code == 200
    # Detached: the box serves no agent it is attached to, so it reads nothing and is
    # no keeper of it — whatever copy it still holds.
    from apps.agents.credentials import vault_keeper

    assert _resolve(fleet).json()["vaults"] == []
    assert vault_keeper._held_workspace(fleet.runner) == []


def test_only_a_workspace_owner_makes_one_and_only_a_manager_changes_it(fleet):
    other = get_user_model().objects.create_user(username="ed2", email="ed2@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet.ws, user=other, role=WorkspaceMembership.EDITOR)
    vid = _ws_vault(fleet)
    c = Client()
    c.force_login(other)
    grant_step_up(c)
    assert c.post("/api/workspaces/connect/vaults", data={"name": "Mine"},
                  content_type="application/json").status_code == 403
    assert c.post(f"/api/vaults/{vid}/attachments", data={"agent": "eva"},
                  content_type="application/json").status_code == 403
    assert c.get(f"/api/vaults/{vid}").status_code == 200   # a member of the workspace may look


def test_a_vault_manager_cannot_attach_an_agent_they_do_not_administer(fleet):
    """Attaching serves the vault's secrets to the agent's turns and makes its people members: a
    manager of the vault (here a direct admin, no more) may do that only for an agent they administer."""
    from apps.agents.credentials import vault_members
    from apps.agents.models import Vault

    vid = _ws_vault(fleet)
    mgr = get_user_model().objects.create_user(username="mgr", email="mgr@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet.ws, user=mgr, role=WorkspaceMembership.EDITOR)
    vault_members.add_member(Vault.objects.get(pk=vid), mgr, role="admin", by=fleet.user)
    c = Client()
    c.force_login(mgr)
    grant_step_up(c)
    res = c.post(f"/api/vaults/{vid}/attachments", data={"agent": "eva"}, content_type="application/json")
    assert res.status_code == 404 and "no such agent" in res.json()["detail"]
    assert fleet.client.get(f"/api/vaults/{vid}").json()["attachments"] == []
    # The workspace's owner administers eva, so the same request from them works.
    assert fleet.client.post(f"/api/vaults/{vid}/attachments", data={"agent": "eva"},
                             content_type="application/json").status_code == 200


def test_a_keeper_grants_a_workspace_vault_too(fleet):
    assert _enable(fleet).status_code == 200
    vid, binding, vk = _ws_enabled(fleet, {"x": "y"})
    ed, ed_priv = _editor_with_a_key(fleet, name="ed3")   # full access to eva → attached user
    work = fleet.client.get(_keeper_url(fleet)).json()["agents"]
    row = next(w for w in work if w.get("vault_id") == vid)
    assert row["agent_id"] == binding and [(p["kind"], p["target"]) for p in row["pending"]] == [
        ("member", str(ed.pk))]
    wrap = ref.wrap_ecdh_es(vk, ed_priv.public_key(), ref.member_info(binding, 1, str(ed.pk)),
                            ec.generate_private_key(ec.SECP256R1()), os.urandom(12))
    res = fleet.client.post(row["grant_path"], data={"kv": 1, "wraps": [
        {"kind": "member", "target": str(ed.pk), "wrap": wrap}]}, content_type="application/json")
    assert res.status_code == 200 and res.json() == {"granted": 1}


def test_replacing_your_vault_key_puts_you_back_in_line_for_workspace_vaults_too(fleet):
    from apps.agents.credentials import workspace_vaults

    assert _enable(fleet).status_code == 200
    vid, _, _ = _ws_enabled(fleet, {"x": "y"})
    v = Vault.objects.get(pk=vid)
    assert VaultKeyWrap.objects.filter(vault=v, kind="member", user=fleet.user).exists()
    zk.forget_member_wraps(fleet.user)   # what PUT /api/vault/keyset {replace: true} runs
    assert not VaultKeyWrap.objects.filter(vault=v, kind="member", user=fleet.user).exists()
    assert ("member", str(fleet.user.pk)) in {(t["kind"], t["target"]) for t in workspace_vaults.pending_targets(v)}


def test_a_keeper_that_lost_the_race_adds_nothing(fleet):
    # Both keepers saw the target pending; the second's write finds a copy under
    # the lock and is refused, so exactly one grant stands.
    assert _enable(fleet).status_code == 200
    before = AgentVaultWrap.objects.get(agent=fleet.agent, kind="member", user=fleet.user).wrap
    with pytest.raises(zk.ZkError) as exc:
        zk.add_wraps(fleet.agent, kv=1, wraps=[ZkWrapIn(**member_wrap(fleet))], user=fleet.user, only_new=True)
    assert exc.value.code == "zk_not_pending"
    assert AgentVaultWrap.objects.get(agent=fleet.agent, kind="member", user=fleet.user).wrap == before


# ---- the keepers' shared record, and announcing a keeper's grant -------------------------

def _pins_value(fleet, kv=1, people=None) -> str:
    import json as _json

    return ref.encrypt_value(fleet.vk, _aid(fleet), "~keeper-pins", kv,
                             _json.dumps({"v": 1, "people": people or {}}), os.urandom(12))


def test_a_keeper_reads_and_writes_the_shared_record_over_the_version_it_read(fleet):
    assert _enable(fleet).status_code == 200
    _editor_with_a_key(fleet)
    [work] = fleet.client.get(_keeper_url(fleet)).json()["agents"]
    assert work["pins"] == {"value": "", "kv": 0, "version": 0}
    assert work["pins_path"] == _keeper_url(fleet, "/eva/pins")
    value = _pins_value(fleet)
    res = fleet.client.put(work["pins_path"], data={"kv": 1, "expected_version": 0, "value": value},
                           content_type="application/json")
    assert res.status_code == 200 and res.json() == {"value": value, "kv": 1, "version": 1}, res.content
    # A second keeper that read version 0 must read again and merge.
    res = fleet.client.put(work["pins_path"], data={"kv": 1, "expected_version": 0, "value": value},
                           content_type="application/json")
    assert res.status_code == 409 and res.json()["error"] == "keeper_pins_stale"
    [work] = fleet.client.get(_keeper_url(fleet)).json()["agents"]
    assert work["pins"]["version"] == 1


def test_a_keeper_too_old_to_know_the_signed_record_does_not_write_it(fleet):
    # A canopy from before the signed record reads one as empty and would write an
    # unsigned record back over it; the record write is refused for it, by version.
    assert _enable(fleet).status_code == 200
    _editor_with_a_key(fleet)
    [work] = fleet.client.get(_keeper_url(fleet)).json()["agents"]
    body = {"kv": 1, "expected_version": 0, "value": _pins_value(fleet)}
    res = fleet.client.put(work["pins_path"], data=body, content_type="application/json",
                           HTTP_X_CANOPY_CLIENT="canopy-cli/0.2.961")
    assert res.status_code == 409 and res.json()["error"] == "keeper_too_old", res.content
    assert "0.2.976" in res.json()["detail"]
    [work] = fleet.client.get(_keeper_url(fleet)).json()["agents"]
    assert work["pins"]["version"] == 0
    res = fleet.client.put(work["pins_path"], data=body, content_type="application/json",
                           HTTP_X_CANOPY_CLIENT="canopy-cli/0.2.1000")
    assert res.status_code == 200, res.content


def test_keeper_too_old_reads_only_a_canopy_version():
    from apps.agents.credentials.vault_keeper import keeper_too_old

    assert keeper_too_old("canopy-cli/0.2.975")
    assert not keeper_too_old("canopy-cli/0.2.976")
    assert not keeper_too_old("canopy-cli/0.3.0")
    assert not keeper_too_old("")
    assert not keeper_too_old("canopy-runner/0.1.0")
    assert not keeper_too_old("canopy-cli/dev")


def test_only_a_holder_of_the_current_key_writes_the_record(fleet):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    res = fleet.client.put(_keeper_url(fleet, "/eva/pins"), content_type="application/json",
                           data={"kv": 1, "expected_version": 0, "value": _pins_value(fleet)})
    assert res.status_code == 403 and res.json()["error"] == "zk_not_a_holder"


def test_a_keepers_grant_to_a_person_is_emailed_to_the_vaults_managers(fleet, settings):
    from django.core import mail

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    assert _enable(fleet).status_code == 200
    user, priv = _editor_with_a_key(fleet)
    mail.outbox.clear()
    res = fleet.client.post(_keeper_url(fleet, "/eva/wraps"), data={"kv": 1, "wraps": [
        member_wrap(fleet, user=user, pub=priv.public_key())]}, content_type="application/json")
    assert res.status_code == 200, res.content
    [msg] = [m for m in mail.outbox if "now has" in m.subject]
    assert msg.to == [fleet.user.email] and user.email in msg.subject


# ---- someone waiting for a vault's key: who is told, and what the vault page says ----------

def test_a_member_waiting_for_a_workspace_vault_is_emailed_to_its_holders(fleet, mailoutbox, django_capture_on_commit_callbacks):
    from apps.agents.credentials import zk_notify
    from apps.agents.models import ZkGrantNotice

    assert _enable(fleet).status_code == 200
    vid, _, _ = _ws_enabled(fleet, {"x": "y"})
    ed, _ = _editor_with_a_key(fleet, name="ed5")   # full access to eva → a member of the attached vault
    t0 = timezone.now()
    _sweep(django_capture_on_commit_callbacks, t0)
    notice = ZkGrantNotice.objects.get(vault_id=vid, kind="member", target=str(ed.pk))
    mailoutbox.clear()
    assert _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE) >= 1
    # Everything waiting on jj, in eva's vault and the Shared one, is ONE summary.
    [msg] = [m for m in mailoutbox if "ed5@dimagi.com" in m.body]
    assert msg.to == ["jj@dimagi.com"] and "the Shared vault" in msg.body and "a new admin" not in msg.body
    notice.refresh_from_db()
    assert f"/vaults/{vid}" in notice.notified["url"]
    assert notice.agent_id is None


def test_the_vault_page_says_who_is_waiting_and_who_can_pass_the_key_on(fleet):
    assert _enable(fleet).status_code == 200
    ed, _ = _editor_with_a_key(fleet, name="ed6")
    body = fleet.client.get("/api/agents/eva/vault/members").json()
    rows = {m["email"]: m for m in body["members"]}
    assert rows["jj@dimagi.com"]["has_copy"] is True
    assert rows["ed6@dimagi.com"]["has_vault_key"] is True and rows["ed6@dimagi.com"]["has_copy"] is False
    assert body["holders"] == {"has_key": True, "people": ["jj@dimagi.com"], "keepers": ["box"]}


# ---- a person who started over with a new key: the browser grant confirms it ---------------

def test_a_person_with_a_new_key_is_emailed_at_once_as_a_new_key(fleet, mailoutbox, django_capture_on_commit_callbacks):

    assert _enable(fleet).status_code == 200
    ed, _ = _editor_with_a_key(fleet, name="ed7")
    UserVaultKeyset.objects.filter(user=ed).update(replaced_at=timezone.now(), key_setup={
        "how": "fresh", "seal": "passphrase", "browser": "Firefox on Windows", "at": timezone.now().isoformat()})
    t0 = timezone.now()
    assert _sweep(django_capture_on_commit_callbacks, t0) >= 1           # no grace: no keeper grants a changed key
    [msg] = [m for m in mailoutbox if "ed7@dimagi.com" in m.subject]
    assert msg.subject == "Canopy: Is it really ed7@dimagi.com? They need access to Eva again"
    # How the key was set up, from canopy-web's own records.
    assert ("(a fresh start (they could not open their old key), sealed with a passphrase, in Firefox on "
            "Windows, on ") in msg.body
    assert "ask ed7@dimagi.com on Slack or a call" in msg.body and "what code they see" in msg.body
    assert f"/w/connect/people/{ed.pk}/confirm-vault-key" in msg.body
    [a] = [a for a in _grant_alerts() if "ed7@dimagi.com" in a.title]
    assert a.url == f"/w/connect/people/{ed.pk}/confirm-vault-key"


def test_someone_joining_for_the_first_time_is_named_as_that_to_the_admins(fleet, mailoutbox, django_capture_on_commit_callbacks):
    from apps.agents.credentials import zk_notify

    assert _enable(fleet).status_code == 200
    _editor_with_a_key(fleet, name="ed8")
    t0 = timezone.now()
    assert _sweep(django_capture_on_commit_callbacks, t0) == 0            # a keeper usually grants a newcomer first
    assert _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE) >= 1
    [msg] = [m for m in mailoutbox if "ed8@dimagi.com" in m.subject]
    assert msg.subject == "Canopy: Let ed8@dimagi.com in to Eva's saved logins?"
    assert "If you expected this" in msg.body and "find out who added them first" in msg.body


def test_many_waits_are_one_summary_to_each_holder_and_one_email_per_sweep(fleet, mailoutbox,
                                                                           django_capture_on_commit_callbacks):
    """A vault getting its first key leaves every member waiting: its holder hears ONCE, a
    summary of all of them, never one email per person (nor twice, from the blocking
    fan-out as well). A later wait adds to that summary with one more email, not a new alert."""
    from apps.agents import alerts_vault_grant as src
    from apps.agents.credentials import zk_notify
    from apps.attention import alerts

    assert _enable(fleet).status_code == 200
    eds = [_editor_with_a_key(fleet, name=f"many{i}")[0] for i in range(3)]
    t0 = timezone.now()
    _sweep(django_capture_on_commit_callbacks, t0)
    assert _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE) == 3   # three waits told...
    assert [m.to for m in mailoutbox] == [["jj@dimagi.com"]]                       # ...in one email
    body = mailoutbox[0].body
    assert all(e.email in body for e in eds) and "3 requests for access to Eva are waiting for you" in body
    assert body.count("Open it: ") == 1 and "/settings/vault-grants" in body
    (a,) = _grant_alerts()
    assert a.handler_user_id == fleet.user.pk and a.subject_key == src.subject_key(fleet.user.pk)
    assert [x.id for x in src.actions(a, fleet.user)] == ["grant", "dismiss"]
    assert all(src.actions(a, e) == [] for e in eds)       # the people waiting are not asked
    # The alert tick and its blocking fan-out agree with the sweep: nothing more is sent.
    alerts.tick(t0 + zk_notify.GRACE)
    assert len(mailoutbox) == 1 and len(_grant_alerts()) == 1
    assert _sweep(django_capture_on_commit_callbacks, t0 + 2 * zk_notify.GRACE) == 0
    assert len(mailoutbox) == 1
    # Someone new waits: the same summary grows, and jj is emailed once more.
    late, _ = _editor_with_a_key(fleet, name="late")
    t1 = t0 + 3 * zk_notify.GRACE
    _sweep(django_capture_on_commit_callbacks, t1)
    assert _sweep(django_capture_on_commit_callbacks, t1 + zk_notify.GRACE) == 1
    assert len(mailoutbox) == 2 and "late@dimagi.com" in mailoutbox[1].body
    (a,) = _grant_alerts()
    assert "4 requests for access" in a.title and a.status == "open"


def test_the_summary_links_the_grant_everything_page_when_there_is_one(fleet, monkeypatch, mailoutbox,
                                                                        django_capture_on_commit_callbacks):
    from apps.agents import alerts_vault_grant as src
    from apps.agents.credentials import zk_notify

    monkeypatch.setattr(src, "GRANT_ALL_PATH", "/vault/grant-all")
    assert _enable(fleet).status_code == 200
    _editor_with_a_key(fleet, name="ga1")
    _editor_with_a_key(fleet, name="ga2")
    t0 = timezone.now()
    _sweep(django_capture_on_commit_callbacks, t0)
    _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE)
    (a,) = _grant_alerts()
    assert a.url.endswith("/vault/grant-all")
    assert "/vault/grant-all" in mailoutbox[0].body


def test_several_waits_link_the_settings_grant_page_by_default(fleet, mailoutbox, django_capture_on_commit_callbacks):
    from apps.agents.credentials import grant_waits, zk_notify

    assert _enable(fleet).status_code == 200
    _editor_with_a_key(fleet, name="gb1")
    _editor_with_a_key(fleet, name="gb2")
    t0 = timezone.now()
    _sweep(django_capture_on_commit_callbacks, t0)
    _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE)
    (a,) = _grant_alerts()
    assert a.url == grant_waits.GRANTS_PATH == "/settings/vault-grants"
    assert "/settings/vault-grants" in mailoutbox[0].body


def test_a_member_who_holds_a_copy_but_cannot_grant_is_never_asked(fleet, mailoutbox, django_capture_on_commit_callbacks):
    from apps.agents.credentials import zk_notify

    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    ed, priv = _editor_with_a_key(fleet, name="ed9")
    assert fleet.client.post(f"{ZK}/wraps", data={"kv": 1, "wraps": [
        member_wrap(fleet, user=ed, pub=priv.public_key())]}, content_type="application/json").status_code == 200
    fleet.agent.refresh_from_db()
    assert zk_notify.holders(fleet.agent) == [fleet.user]
    body = fleet.client.get("/api/agents/eva/vault/members").json()
    assert body["holders"]["people"] == ["jj@dimagi.com"]   # ed9 holds a copy but can't let anyone in
    t0 = timezone.now()
    _sweep(django_capture_on_commit_callbacks, t0)
    assert _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE) == 1        # the device, to jj only
    assert [m.to for m in mailoutbox] == [["jj@dimagi.com"]]
    # box is jj's own machine and jj holds the key: theirs to finish, nobody else's to vouch for.
    assert "Let your computer box work with Eva" in mailoutbox[0].subject
    assert "let it in with one passkey touch" in mailoutbox[0].body


def test_a_machine_its_own_person_can_grant_is_told_to_them_alone(fleet, mailoutbox, django_capture_on_commit_callbacks):
    """mtheis approved their own laptop and holds sift's key: asking every other admin
    'would you let them read it?' is noise — they already do. Tell only them."""
    from apps.agents.credentials import zk_notify

    assert _enable(fleet).status_code == 200
    ed, priv, key, ecdh, c = _members_own_laptop(fleet, "mt")
    assert fleet.client.post(f"{ZK}/wraps", data={"kv": 1, "wraps": [
        member_wrap(fleet, user=ed, pub=priv.public_key())]}, content_type="application/json").status_code == 200
    assert c.post(f"/api/runner-device-keys/{key.pk}/approve").status_code == 200
    fleet.agent.refresh_from_db()
    assert ("device", str(key.pk)) in {(t["kind"], t["target"]) for t in zk.pending_targets(fleet.agent)}
    t0 = timezone.now()
    _sweep(django_capture_on_commit_callbacks, t0)
    assert _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE) == 1
    assert [m.to for m in mailoutbox] == [["mt@dimagi.com"]]      # not jj, the admin
    assert "Let your computer mt-laptop work with Eva" in mailoutbox[0].subject
    assert "Nobody else has been asked" in mailoutbox[0].body


def test_a_machine_whose_person_is_waiting_too_is_asked_about_as_the_person_only(fleet, mailoutbox, django_capture_on_commit_callbacks):
    from apps.agents.credentials import zk_notify
    from apps.agents.models import ZkGrantNotice

    assert _enable(fleet).status_code == 200
    ed, _ = _editor_with_a_key(fleet, name="ed10")
    # Their own computer (no runner app), which reads eva's secrets because they administer it.
    AgentAdmin.objects.create(agent=fleet.agent, user=ed, granted_by=fleet.user)
    laptop = Runner.objects.create(name="DIM-SI-W021", kind=Runner.COMPUTER, owner=ed, status=Runner.ONLINE,
                                   workspace=fleet.ws, last_heartbeat_at=timezone.now(), capabilities={})
    # ed10 registers and approves their own laptop, as `canopy agent use` has them do.
    res = Client().post("/api/runner-device-keys/", content_type="application/json",
                        HTTP_AUTHORIZATION=f"Bearer {pat_token(ed)}",
                        data={"runner": str(laptop.pk), "public_jwk": _jwk(ec.generate_private_key(ec.SECP256R1())),
                              "kind": "tpm", "label": "DIM-SI-W021 (Windows)",
                              "ecdh_public_jwk": ref.jwk(ec.generate_private_key(ec.SECP256R1()).public_key())})
    assert res.status_code in (200, 201), res.content
    key = RunnerDeviceKey.objects.get(pk=res.json()["id"])
    theirs = Client()
    theirs.force_login(ed)
    grant_step_up(theirs)
    assert theirs.post(f"/api/runner-device-keys/{key.pk}/approve").status_code == 200
    fleet.agent.refresh_from_db()
    pending = {(t["kind"], t["target"]) for t in zk.pending_targets(fleet.agent)}
    assert ("device", str(key.pk)) in pending and ("member", str(ed.pk)) in pending
    t0 = timezone.now()
    _sweep(django_capture_on_commit_callbacks, t0)
    _sweep(django_capture_on_commit_callbacks, t0 + zk_notify.GRACE)
    assert [m.subject for m in mailoutbox if "ed10@dimagi.com" in m.subject and "first time" in m.body]
    assert not [m for m in mailoutbox if "DIM-SI-W021" in m.subject]
    notice = ZkGrantNotice.objects.get(agent=fleet.agent, kind="device", target=str(key.pk))
    assert notice.notified == {"folded_into_person": "ed10@dimagi.com"}


def test_replacing_your_key_records_when(fleet):
    ks = UserVaultKeyset.objects.get(user=fleet.user)
    assert ks.replaced_at is None
    zk.put_keyset(fleet.user, public_jwk=_jwk(ec.generate_private_key(ec.SECP256R1()).public_key()),
                  seals=ks.seals, replace=True)
    assert UserVaultKeyset.objects.get(user=fleet.user).replaced_at is not None


def test_an_owner_records_the_key_they_granted_to_from_the_browser(fleet):
    assert _enable(fleet).status_code == 200
    state = fleet.client.get(ZK).json()
    assert state["pins"] == {"value": "", "kv": 0, "version": 0}
    grant_step_up(fleet.client)
    res = fleet.client.put(f"{ZK}/pins", content_type="application/json",
                           data={"kv": 1, "expected_version": 0, "value": _pins_value(fleet)})
    assert res.status_code == 200 and res.json()["version"] == 1, res.content
    assert fleet.client.get(ZK).json()["pins"]["version"] == 1
    res = fleet.client.put(f"{ZK}/pins", content_type="application/json",
                           data={"kv": 1, "expected_version": 0, "value": _pins_value(fleet)})
    assert res.status_code == 409 and res.json()["error"] == "keeper_pins_stale"


def test_a_member_cannot_write_the_keepers_record(fleet):
    from django.test import Client

    assert _enable(fleet).status_code == 200
    ed, _ = _editor_with_a_key(fleet, name="ed8")
    c = Client()
    c.force_login(ed)
    grant_step_up(c)
    res = c.put(f"{ZK}/pins", content_type="application/json",
                data={"kv": 1, "expected_version": 0, "value": _pins_value(fleet)})
    assert res.status_code == 403


# ---- a workspace vault rotates as an agent's does (one engine: credentials/vault_engine.py) ----

def _ws_rotate(fleet, vid, binding, wraps, plain, *, new_kv=2, vk):
    values = [{"name": n, "value_zk": ref.encrypt_value(vk, binding, n, new_kv, v, os.urandom(12))}
              for n, v in plain.items()]
    return fleet.client.post(f"/api/vaults/{vid}/zk/rotate", content_type="application/json",
                             data={"new_kv": new_kv, "wraps": wraps, "values": values})


def test_a_workspace_vault_rotates_every_copy_and_value(fleet):
    assert _enable(fleet).status_code == 200
    plain = {"gog-oauth-client": "client-json"}
    vid, binding, _vk = _ws_enabled(fleet, plain)
    vk2 = os.urandom(32)
    res = _ws_rotate(fleet, vid, binding, _ws_wraps(fleet, binding, vk2, kv=2), plain, vk=vk2)
    assert res.status_code == 200, res.content
    assert res.json()["kv"] == 2
    assert set(VaultKeyWrap.objects.filter(vault_id=vid).values_list("kv", flat=True)) == {2}
    assert set(VaultSecret.objects.filter(vault_id=vid).values_list("kv", flat=True)) == {2}
    [layer] = _resolve(fleet).json()["vaults"]
    got = ref.unwrap_ecdh_es(layer["wrap"], fleet.ecdh, ref.device_info(binding, 2, fleet.device.ecdh_jkt))
    assert got == vk2
    assert ref.decrypt_value(vk2, binding, "gog-oauth-client", 2, layer["values"]["gog-oauth-client"]) == "client-json"


def test_a_workspace_vault_rotation_must_rewrap_everyone_still_eligible(fleet):
    assert _enable(fleet).status_code == 200
    plain = {"kindora": "shared-kin"}
    vid, binding, _vk = _ws_enabled(fleet, plain)
    vk2 = os.urandom(32)
    mem, dev, rec = _ws_wraps(fleet, binding, vk2, kv=2)
    res = _ws_rotate(fleet, vid, binding, [mem, rec], plain, vk=vk2)
    assert res.status_code == 422 and res.json()["error"] == "zk_rewrap_required"
    assert str(fleet.device.pk) in res.json()["detail"]
    res = _ws_rotate(fleet, vid, binding, _ws_wraps(fleet, binding, vk2, kv=3), plain, new_kv=3, vk=vk2)
    assert res.status_code == 409 and res.json()["error"] == "zk_kv_mismatch"
    res = _ws_rotate(fleet, vid, binding, [mem, dev, rec], {}, vk=vk2)
    assert res.status_code == 422 and res.json()["error"] == "zk_values_incomplete"


def test_a_workspace_vault_rotation_leaves_out_a_revoked_machine(fleet):
    assert _enable(fleet).status_code == 200
    plain = {"kindora": "shared-kin"}
    vid, binding, _vk = _ws_enabled(fleet, plain)
    fleet.client.delete(f"/api/runner-device-keys/{fleet.device.pk}")
    state = fleet.client.get(f"/api/vaults/{vid}/zk").json()
    assert state["rotation_recommended"] is True
    vk2 = os.urandom(32)
    mem, _dev, rec = _ws_wraps(fleet, binding, vk2, kv=2)
    res = _ws_rotate(fleet, vid, binding, [mem, rec], plain, vk=vk2)
    assert res.status_code == 200, res.content
    assert not VaultKeyWrap.objects.filter(vault_id=vid, kind="device").exists()
    assert res.json()["rotation_recommended"] is False


def test_a_browser_rotates_a_workspace_vault_only_after_a_passkey_step_up(fleet):
    assert _enable(fleet).status_code == 200
    plain = {"kindora": "shared-kin"}
    vid, binding, _vk = _ws_enabled(fleet, plain)
    c = Client()
    c.force_login(fleet.user)
    vk2 = os.urandom(32)
    res = c.post(f"/api/vaults/{vid}/zk/rotate", content_type="application/json",
                 data={"new_kv": 2, "wraps": _ws_wraps(fleet, binding, vk2, kv=2), "values": []})
    assert res.status_code == 403 and res.json()["error"] == "step_up_required"


# ---- a member's own machine: they sign for it, a keeper grants it ----

def _members_own_laptop(fleet, name):
    """A vault member who does NOT manage it registers and approves their own computer,
    which reads the agent through their license (as a licensed member's machine reads an agent)."""
    ed, priv = _editor_with_a_key(fleet, name=name)
    AgentLicense.objects.create(agent=fleet.agent, user=ed, status=AgentLicense.ACTIVE, basis="test")
    laptop = Runner.objects.create(name=f"{name}-laptop", kind=Runner.COMPUTER, owner=ed, private=True,
                                   status=Runner.ONLINE, workspace=fleet.ws, last_heartbeat_at=timezone.now(),
                                   capabilities={})
    ecdh = ec.generate_private_key(ec.SECP256R1())
    res = Client().post("/api/runner-device-keys/", content_type="application/json",
                        HTTP_AUTHORIZATION=f"Bearer {pat_token(ed)}",
                        data={"runner": str(laptop.pk), "public_jwk": _jwk(ec.generate_private_key(ec.SECP256R1())),
                              "kind": "tpm", "label": f"{name} (Windows)",
                              "ecdh_public_jwk": ref.jwk(ecdh.public_key())})
    assert res.status_code in (200, 201), res.content
    key = RunnerDeviceKey.objects.get(pk=res.json()["id"])
    c = Client()
    c.force_login(ed)
    grant_step_up(c)
    return ed, priv, key, ecdh, c


def _endorse_device(fleet, key, ecdh, priv, by):
    e = ref.endorse(_aid(fleet), "device", key.ecdh_jkt, ecdh.public_key(), priv, str(by.pk))
    return {k: e[k] for k in ("kind", "target", "key_jkt", "by_jkt", "sig")}


def test_a_member_approving_their_own_machine_is_asked_to_sign_for_it_and_a_keeper_grants_it(fleet):
    assert _enable(fleet).status_code == 200
    ed, priv, key, ecdh, c = _members_own_laptop(fleet, "beth")
    # Wrap the member themselves first, as an owner would have: only the MACHINE waits.
    assert fleet.client.post(f"{ZK}/wraps", content_type="application/json", data={"kv": 1, "wraps": [
        member_wrap(fleet, user=ed, pub=priv.public_key())]}).status_code == 200
    res = c.post(f"/api/runner-device-keys/{key.pk}/approve")
    assert res.status_code == 200, res.content
    body = res.json()
    assert body["zk_pending_agents"] == []          # they manage nothing: no grant to offer
    [entry] = body["zk_vouch_agents"]
    assert (entry["slug"], entry["agent_id"], entry["kv"]) == ("eva", _aid(fleet), 1)
    assert entry["my_wrap"] is not None             # their own copy, to hand the key over with
    key.refresh_from_db()

    # Before they sign, the owner's box will not pass the key on.
    [work] = fleet.client.get(_keeper_url(fleet)).json()["agents"]
    assert ("device", str(key.pk)) in {(p["kind"], p["target"]) for p in work["pending"]}
    assert not [e for e in work["endorsements"] if e["target"] == key.ecdh_jkt]

    res = c.post(f"{ZK}/endorsements", content_type="application/json",
                 data={"endorsements": [_endorse_device(fleet, key, ecdh, priv, ed)]})
    assert res.status_code == 200 and res.json() == {"stored": 1}, res.content
    [work] = fleet.client.get(_keeper_url(fleet)).json()["agents"]
    [mine] = [e for e in work["endorsements"] if e["target"] == key.ecdh_jkt]
    assert mine["by"] == str(ed.pk)


def test_a_member_vouches_for_nobody_but_their_own_machine(fleet):
    assert _enable(fleet).status_code == 200
    ed, priv, key, ecdh, c = _members_own_laptop(fleet, "beth2")
    assert c.post(f"/api/runner-device-keys/{key.pk}/approve").status_code == 200
    key.refresh_from_db()
    # Someone else's machine (the owner's box) — refused.
    res = c.post(f"{ZK}/endorsements", content_type="application/json",
                 data={"endorsements": [_endorse_device(fleet, fleet.device, fleet.ecdh, priv, ed)]})
    assert res.status_code == 403 and res.json()["error"] == "zk_not_your_machine", res.content
    # Another person — refused too: only the vault's managers confirm people.
    other, other_priv = _editor_with_a_key(fleet, name="other")
    e = ref.endorse(_aid(fleet), "member", str(other.pk), other_priv.public_key(), priv, str(ed.pk))
    res = c.post(f"{ZK}/endorsements", content_type="application/json",
                 data={"endorsements": [{k: e[k] for k in ("kind", "target", "key_jkt", "by_jkt", "sig")}]})
    assert res.status_code == 403 and res.json()["error"] == "zk_not_your_machine", res.content


def _my_copy_to_my_machine(fleet, ed, priv, key, ecdh, entry):
    """What the browser does in the approval touch: open MY member wrap with my keyset,
    wrap the vault key to my machine."""
    vk = ref.unwrap_ecdh_es(entry["my_wrap"], priv, ref.member_info(_aid(fleet), entry["kv"], str(ed.pk)))
    return device_wrap(fleet, kv=entry["kv"], vk=vk, key=key, ecdh=ecdh), vk


def test_a_member_hands_their_own_machine_the_key_from_their_own_copy(fleet):
    """No owner, admin or keeper: a member who holds the vault key approves their own new
    laptop and their browser gives it the key, which the machine then opens."""
    from apps.agents.credentials import zk

    assert _enable(fleet).status_code == 200
    ed, priv, key, ecdh, c = _members_own_laptop(fleet, "amie")
    assert fleet.client.post(f"{ZK}/wraps", content_type="application/json", data={"kv": 1, "wraps": [
        member_wrap(fleet, user=ed, pub=priv.public_key())]}).status_code == 200
    res = c.post(f"/api/runner-device-keys/{key.pk}/approve")
    assert res.status_code == 200, res.content
    [entry] = res.json()["zk_vouch_agents"]
    key.refresh_from_db()
    fleet.agent.refresh_from_db()
    assert zk.device_waits(fleet.agent, key)

    wrap, vk = _my_copy_to_my_machine(fleet, ed, priv, key, ecdh, entry)
    assert vk == fleet.vk
    res = c.post(f"{ZK}/wraps/mine", content_type="application/json", data={"kv": 1, "wraps": [wrap]})
    assert res.status_code == 200 and res.json() == {"granted": 1}, res.content
    assert not zk.device_waits(fleet.agent, key)
    stored = AgentVaultWrap.objects.get(agent=fleet.agent, kv=1, kind="device", device_key=key)
    assert ref.unwrap_ecdh_es(stored.wrap, ecdh, ref.device_info(_aid(fleet), 1, key.ecdh_jkt)) == fleet.vk
    # Nothing more waits on the machine, so nothing more is offered.
    assert c.get(f"/api/runner-device-keys/?runner={key.runner_id}").json()[0]["zk_vouch_agents"] == []


def test_a_member_grants_only_their_own_waiting_machine_from_a_copy_they_hold(fleet):
    assert _enable(fleet).status_code == 200
    ed, priv, key, ecdh, c = _members_own_laptop(fleet, "amie2")
    res = c.post(f"/api/runner-device-keys/{key.pk}/approve")
    [entry] = res.json()["zk_vouch_agents"]
    assert entry["my_wrap"] is None                     # no copy of the key yet
    key.refresh_from_db()
    wrap = device_wrap(fleet, key=key, ecdh=ecdh)
    res = c.post(f"{ZK}/wraps/mine", content_type="application/json", data={"kv": 1, "wraps": [wrap]})
    assert res.status_code == 409 and res.json()["error"] == "zk_no_copy", res.content

    assert fleet.client.post(f"{ZK}/wraps", content_type="application/json", data={"kv": 1, "wraps": [
        member_wrap(fleet, user=ed, pub=priv.public_key())]}).status_code == 200
    # Not someone else's machine, nor a person.
    for other in (device_wrap(fleet), member_wrap(fleet, user=ed, pub=priv.public_key())):
        res = c.post(f"{ZK}/wraps/mine", content_type="application/json", data={"kv": 1, "wraps": [other]})
        assert res.status_code == 403 and res.json()["error"] == "zk_not_your_machine", res.content
    # Without a fresh passkey touch, a browser is asked for one.
    plain = Client()
    plain.force_login(ed)
    res = plain.post(f"{ZK}/wraps/mine", content_type="application/json", data={"kv": 1, "wraps": [wrap]})
    assert res.status_code == 403 and res.json()["error"] == "step_up_required", res.content
    # Once granted it is never replaced from here.
    assert c.post(f"{ZK}/wraps/mine", content_type="application/json",
                  data={"kv": 1, "wraps": [wrap]}).status_code == 200
    res = c.post(f"{ZK}/wraps/mine", content_type="application/json", data={"kv": 1, "wraps": [wrap]})
    assert res.status_code == 409 and res.json()["error"] == "zk_not_pending", res.content


def test_someone_outside_the_vault_grants_no_machine(fleet):
    assert _enable(fleet).status_code == 200
    ed, priv, key, ecdh, c = _members_own_laptop(fleet, "amie3")
    assert c.post(f"/api/runner-device-keys/{key.pk}/approve").status_code == 200
    key.refresh_from_db()
    _leave_the_vault(fleet)
    res = c.post(f"{ZK}/wraps/mine", content_type="application/json",
                 data={"kv": 1, "wraps": [device_wrap(fleet, key=key, ecdh=ecdh)]})
    assert res.status_code == 403, res.content


# ---- a workspace vault: a member hands its key to their own machine ----------------------

def _ws_member_with_laptop(fleet, name):
    """A member of the Shared vault (they use eva, which it serves) who does not manage it,
    holding their own copy of its key, with their own approved laptop waiting for one."""
    from apps.agents.credentials import vault_members

    assert _enable(fleet).status_code == 200
    vid, binding, vk = _ws_enabled(fleet, {"gog-oauth-client-web": "client-json"})
    ed, priv, key, ecdh, c = _members_own_laptop(fleet, name)
    assert c.post(f"/api/runner-device-keys/{key.pk}/approve").status_code == 200
    key.refresh_from_db()
    v = Vault.objects.get(pk=vid)
    assert vault_members.role_of(v, ed) == "member"
    copy = {"kind": "member", "target": str(ed.pk), "wrap": ref.wrap_ecdh_es(
        vk, priv.public_key(), ref.member_info(binding, 1, str(ed.pk)),
        ec.generate_private_key(ec.SECP256R1()), os.urandom(12))}
    assert fleet.client.post(f"/api/vaults/{vid}/zk/wraps", content_type="application/json",
                             data={"kv": 1, "wraps": [copy]}).status_code == 200
    return vid, binding, vk, ed, priv, key, ecdh, c


def _ws_device_wrap(binding, vk, key, ecdh, kv=1):
    return {"kind": "device", "target": str(key.pk), "wrap": ref.wrap_ecdh_es(
        vk, ecdh.public_key(), ref.device_info(binding, kv, key.ecdh_jkt),
        ec.generate_private_key(ec.SECP256R1()), os.urandom(12))}


def test_a_workspace_vault_member_hands_their_own_machine_the_key_from_their_own_copy(fleet):
    """No admin or keeper: a member holding a copy of a workspace vault's key gives their own
    machine (it runs an agent the vault serves) a copy, which the machine then opens."""
    vid, binding, vk, ed, priv, key, ecdh, c = _ws_member_with_laptop(fleet, "lili")
    assert c.get(f"/api/vaults/{vid}/zk").status_code == 403         # not a manager: no full state
    mine = c.get(f"/api/vaults/{vid}/zk/mine").json()
    assert mine["agent_id"] == binding and mine["kv"] == 1
    assert [(w["kind"], w["target"]) for w in mine["wraps"]] == [("member", str(ed.pk))]
    assert [(p["kind"], p["target"]) for p in mine["pending"]] == [("device", str(key.pk))]
    # What the browser does: open MY copy with my keyset, wrap the key to my machine.
    opened = ref.unwrap_ecdh_es(mine["wraps"][0]["wrap"], priv, ref.member_info(binding, 1, str(ed.pk)))
    assert opened == vk
    res = c.post(f"/api/vaults/{vid}/zk/wraps/mine", content_type="application/json",
                 data={"kv": 1, "wraps": [_ws_device_wrap(binding, opened, key, ecdh)]})
    assert res.status_code == 200 and res.json() == {"granted": 1}, res.content
    stored = VaultKeyWrap.objects.get(vault_id=vid, kv=1, kind="device", device_key=key)
    assert ref.unwrap_ecdh_es(stored.wrap, ecdh, ref.device_info(binding, 1, key.ecdh_jkt)) == vk
    assert c.get(f"/api/vaults/{vid}/zk/mine").json()["pending"] == []


def test_a_workspace_vault_member_sees_and_grants_only_their_own_machine(fleet):
    vid, binding, vk, ed, priv, key, ecdh, c = _ws_member_with_laptop(fleet, "lili2")
    # The fleet box waits too (it is jj's, not theirs): not shown, and refused.
    VaultKeyWrap.objects.filter(vault_id=vid, kind="device", device_key=fleet.device).delete()
    assert fleet.device.pk not in {p["target"] for p in c.get(f"/api/vaults/{vid}/zk/mine").json()["pending"]}
    for other in (_ws_device_wrap(binding, vk, fleet.device, fleet.ecdh),
                  {"kind": "member", "target": str(fleet.user.pk), "wrap": {}}):
        res = c.post(f"/api/vaults/{vid}/zk/wraps/mine", content_type="application/json",
                     data={"kv": 1, "wraps": [other]})
        assert res.status_code in (403, 422), res.content
        if res.status_code == 403:
            assert res.json()["error"] == "zk_not_your_machine", res.content
    # Without a fresh passkey touch, a browser is asked for one.
    plain = Client()
    plain.force_login(ed)
    res = plain.post(f"/api/vaults/{vid}/zk/wraps/mine", content_type="application/json",
                     data={"kv": 1, "wraps": [_ws_device_wrap(binding, vk, key, ecdh)]})
    assert res.status_code == 403 and res.json()["error"] == "step_up_required", res.content
    # Once granted it is never replaced from here.
    wrap = _ws_device_wrap(binding, vk, key, ecdh)
    assert c.post(f"/api/vaults/{vid}/zk/wraps/mine", content_type="application/json",
                  data={"kv": 1, "wraps": [wrap]}).status_code == 200
    res = c.post(f"/api/vaults/{vid}/zk/wraps/mine", content_type="application/json", data={"kv": 1, "wraps": [wrap]})
    assert res.status_code == 409 and res.json()["error"] == "zk_not_pending", res.content


def test_a_workspace_vault_member_without_a_copy_grants_nothing(fleet):
    vid, binding, vk, ed, priv, key, ecdh, c = _ws_member_with_laptop(fleet, "lili3")
    VaultKeyWrap.objects.filter(vault_id=vid, kind="member", user=ed).delete()
    assert c.get(f"/api/vaults/{vid}/zk/mine").json()["wraps"] == []
    res = c.post(f"/api/vaults/{vid}/zk/wraps/mine", content_type="application/json",
                 data={"kv": 1, "wraps": [_ws_device_wrap(binding, vk, key, ecdh)]})
    assert res.status_code == 409 and res.json()["error"] == "zk_no_copy", res.content


def test_someone_outside_a_workspace_vault_reads_and_grants_nothing_of_it(fleet):
    vid, binding, vk, ed, priv, key, ecdh, c = _ws_member_with_laptop(fleet, "lili4")
    # Not in the workspace, nor a member of the vault by any path: it does not exist for them.
    outsider = get_user_model().objects.create_user(username="out", email="out@dimagi.com")
    o = Client()
    o.force_login(outsider)
    grant_step_up(o)
    assert o.get(f"/api/vaults/{vid}/zk/mine").status_code == 404
    res = o.post(f"/api/vaults/{vid}/zk/wraps/mine", content_type="application/json",
                 data={"kv": 1, "wraps": [_ws_device_wrap(binding, vk, key, ecdh)]})
    assert res.status_code == 404, res.content
    # A member who has left (the vault no longer serves eva) gets nothing of it either.
    from apps.agents.credentials import vault_members

    [att] = fleet.client.get(f"/api/vaults/{vid}").json()["attachments"]
    assert fleet.client.delete(f"/api/vaults/{vid}/attachments/{att['id']}").status_code == 200
    assert vault_members.role_of(Vault.objects.get(pk=vid), ed) is None
    assert c.get(f"/api/vaults/{vid}/zk/mine").status_code == 403
    res = c.post(f"/api/vaults/{vid}/zk/wraps/mine", content_type="application/json",
                 data={"kv": 1, "wraps": [_ws_device_wrap(binding, vk, key, ecdh)]})
    assert res.status_code == 403, res.content


def test_a_workspace_vault_member_who_can_grant_their_machine_is_told_alone(fleet):
    from apps.agents.credentials import zk_notify

    vid, binding, vk, ed, priv, key, ecdh, c = _ws_member_with_laptop(fleet, "lili5")
    [w] = [w for w in zk_notify._vaults() if w.where.get("vault") is not None and str(w.vault.pk) == vid]
    assert w.self_grant(ed.pk)
    VaultKeyWrap.objects.filter(vault_id=vid, kind="member", user=ed).delete()
    assert not w.self_grant(ed.pk)


def test_someone_outside_the_vault_vouches_for_nothing(fleet):
    assert _enable(fleet).status_code == 200
    ed, priv, key, ecdh, c = _members_own_laptop(fleet, "beth3")
    assert c.post(f"/api/runner-device-keys/{key.pk}/approve").status_code == 200
    key.refresh_from_db()
    _leave_the_vault(fleet)  # the agent's vault no longer follows its access list
    res = c.post(f"{ZK}/endorsements", content_type="application/json",
                 data={"endorsements": [_endorse_device(fleet, key, ecdh, priv, ed)]})
    assert res.status_code == 403, res.content


# ---- a person confirms their own box for a zk workspace vault (DIM-SA-W175) -----------------
# gshubdesk: owned by its person, zk_kv 0 (values already readable, so no Give access and no
# agent vault key), served by the Shared workspace vault. Neither agent-vault list named the
# box, approving it signed nothing, and Shared's keepers skipped it forever.

def _owners_own_box(fleet, name="isma-box"):
    from apps.agents.models import Vault

    _keyless(fleet)                                   # eva: kv 0, nothing stored
    vid, binding, vk = _ws_enabled(fleet, {"gog-oauth-client-web": "x"})
    box = Runner.objects.create(name=name, kind=Runner.COMPUTER, owner=fleet.user, private=True,
                                status=Runner.ONLINE, workspace=fleet.ws, last_heartbeat_at=timezone.now(),
                                capabilities={})
    RunnerAssignment.objects.create(agent=fleet.agent, runner=box, rank=0)
    ecdh = ec.generate_private_key(ec.SECP256R1())
    key = _register(fleet, ec.generate_private_key(ec.SECP256R1()), ecdh, runner=box)
    return Vault.objects.get(pk=vid), binding, vk, box, key, ecdh


def _named(entries):
    return [(e["slug"], e["agent_id"]) for e in entries]


def _vouch_row(fleet, box):
    [row] = fleet.client.get(f"/api/runner-device-keys/?runner={box.pk}").json()
    return row


def test_an_owner_approving_their_own_box_for_a_kv0_agent_signs_it_and_a_keeper_grants_it(fleet):
    from apps.agents.credentials import zk_endorse

    vault, binding, vk, box, key, ecdh = _owners_own_box(fleet)
    assert fleet.agent.is_admin(fleet.user)
    # The approve screen (key still pending) already names the agent to sign under, so the
    # approval touch signs it — approveAndGrant no longer returns early.
    row = _vouch_row(fleet, box)
    assert row["status"] == "pending" and _named(row["zk_vouch_agents"]) == [("eva", _aid(fleet))]
    res = fleet.client.post(f"/api/runner-device-keys/{key.pk}/approve")
    assert res.status_code == 200 and _named(res.json()["zk_vouch_agents"]) == [("eva", _aid(fleet))]
    key.refresh_from_db()

    # The person's own signature, under the kv-0 agent.
    res = fleet.client.post(f"{ZK}/endorsements", content_type="application/json",
                            data={"endorsements": [_endorse_device(fleet, key, ecdh, fleet.member_priv, fleet.user)]})
    assert res.status_code == 200 and res.json() == {"stored": 1}, res.content
    assert _vouch_row(fleet, box)["zk_vouch_agents"] == []      # nothing more to confirm

    # One keeper pass: Shared's work lists the box AND a verifiable signature for it, and the
    # keeper's wrap is accepted.
    work = fleet.client.get(_keeper_url(fleet)).json()["agents"]
    w = next(x for x in work if x.get("vault_id") == str(vault.pk))
    assert ("device", str(key.pk)) in {(p["kind"], p["target"]) for p in w["pending"]}
    [e] = [e for e in w["endorsements"] if e["target"] == key.ecdh_jkt]
    assert e["by"] == str(fleet.user.pk) and e["agent_id"] == _aid(fleet)
    assert zk_endorse.verify(e["agent_id"], kind="device", target=key.ecdh_jkt, key_jkt=key.ecdh_jkt,
                             sig=e["sig"], endorser_jwk=e["by_public_jwk"])
    wrap = ref.wrap_ecdh_es(vk, ecdh.public_key(), ref.device_info(binding, 1, key.ecdh_jkt),
                            ec.generate_private_key(ec.SECP256R1()), os.urandom(12))
    res = fleet.client.post(w["grant_path"], content_type="application/json",
                            data={"kv": 1, "wraps": [{"kind": "device", "target": str(key.pk), "wrap": wrap}]})
    assert res.status_code == 200 and res.json() == {"granted": 1}, res.content
    assert _vouch_row(fleet, box)["zk_vouch_agents"] == []      # it holds the key now


def test_a_box_approved_before_this_is_offered_confirm_access(fleet):
    # The five boxes stuck on Shared were approved long ago: their row offers Confirm access now.
    vault, binding, vk, box, key, ecdh = _owners_own_box(fleet)
    assert fleet.client.post(f"/api/runner-device-keys/{key.pk}/approve").status_code == 200
    row = _vouch_row(fleet, box)
    assert row["status"] == "active" and _named(row["zk_vouch_agents"]) == [("eva", _aid(fleet))]


def test_a_box_whose_person_is_in_no_served_agents_vault_is_offered_nothing(fleet):
    # Nobody can sign it: no Confirm access that would fail. The vault's admin gives it access.
    vault, binding, vk, box, key, ecdh = _owners_own_box(fleet, "orphan-box")
    assert fleet.client.post(f"/api/runner-device-keys/{key.pk}/approve").status_code == 200
    _leave_the_vault(fleet)
    assert _vouch_row(fleet, box)["zk_vouch_agents"] == []


def test_someone_elses_box_is_not_theirs_to_confirm(fleet):
    from apps.agents.credentials import workspace_vouch

    vault, binding, vk, box, key, ecdh = _owners_own_box(fleet)
    other = get_user_model().objects.create_user(username="nb", email="nb@dimagi.com")
    assert workspace_vouch.agents_to_sign_under(fleet.user.pk, key) != []
    assert workspace_vouch.agents_to_sign_under(other.pk, key) == []


def test_the_workspace_vouch_reads_once_per_request_not_per_key(fleet):
    # The listing asks this of every key: after the first, another key costs at most the
    # one endorsement read, however many workspace vaults and agents there are.
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.agents.credentials import workspace_vouch
    from apps.harness import device_keys

    vault, binding, vk, box, key, ecdh = _owners_own_box(fleet)
    key2 = _register(fleet, ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1()),
                     runner=_second_box(fleet))
    # As the listing reads it (`list_runner_device_keys`).
    key2 = RunnerDeviceKey.objects.select_related("runner__owner", "approved_by").get(pk=key2.pk)
    facts = device_keys.serving_facts(list(Agent.objects.select_related("workspace", "owner")))
    assert [a.slug for a in workspace_vouch.agents_to_sign_under(fleet.user.pk, key, facts)] == ["eva"]
    with CaptureQueriesContext(connection) as q:
        assert [a.slug for a in workspace_vouch.agents_to_sign_under(fleet.user.pk, key2, facts)] == ["eva"]
    assert len(q.captured_queries) <= 1, [x["sql"][:200] for x in q.captured_queries]


def _second_box(fleet):
    box = Runner.objects.create(name="isma-box-2", kind=Runner.COMPUTER, owner=fleet.user, private=True,
                                status=Runner.ONLINE, workspace=fleet.ws, last_heartbeat_at=timezone.now(),
                                capabilities={})
    RunnerAssignment.objects.create(agent=fleet.agent, runner=box, rank=0)
    return box
# ---- what one read of a workspace vault costs as the fleet grows --------------------------
# Shared (dimagi) is attached to a whole workspace and held by dozens of machines; its page
# is slow if each machine holding a copy re-reads the vault's members, its runners and
# every agent it serves, and asks "does this box serve this agent" with a fresh read of
# the fleet each time. These pin each read's query count
# to the vault, not to machines x agents.

def _grow_vault(fleet, vault: Vault, *, machines: int, agents: int, tag: str, wrapped: bool = True) -> None:
    """`agents` more agents in the vault's workspace, and `machines` more boxes running
    eva that each hold a copy of the vault's key."""
    for i in range(agents):
        Agent.objects.create(slug=f"a-{tag}-{i}", name=f"A{i}", workspace=fleet.ws, owner=fleet.user)
    now = timezone.now()
    for i in range(machines):
        box = Runner.objects.create(name=f"box-{tag}-{i}", kind=Runner.CLOUD, owner=fleet.user,
                                    status=Runner.ONLINE, workspace=fleet.ws, last_heartbeat_at=now, capabilities={})
        RunnerAssignment.objects.create(agent=fleet.agent, runner=box, rank=0)
        jwk = ref.jwk(ec.generate_private_key(ec.SECP256R1()).public_key())
        key = RunnerDeviceKey.objects.create(
            runner=box, jkt=uuid.uuid4().hex, kind="secure-enclave", status=RunnerDeviceKey.ACTIVE,
            approved_by=fleet.user, approved_at=now, ecdh_jkt=ref.jwk_thumbprint(jwk) if hasattr(ref, "jwk_thumbprint")
            else uuid.uuid4().hex, ecdh_public_jwk=jwk, ecdh_approved_at=now, ecdh_approved_by=fleet.user)
        if wrapped:
            VaultKeyWrap.objects.create(vault=vault, kv=vault.kv, kind="device", device_key=key, wrap={"x": 1})


def _read_queries(fleet, path: str) -> int:
    with CaptureQueriesContext(connection) as q:
        res = fleet.client.get(path)
    assert res.status_code == 200, res.content
    return len(q.captured_queries)


def _attached_to_connect(fleet) -> Vault:
    vid, _, _ = _ws_enabled(fleet, {"gog-oauth-client-web": "x"})
    assert fleet.client.post(f"/api/vaults/{vid}/attachments", data={"workspace": "connect"},
                             content_type="application/json").status_code == 200
    return Vault.objects.get(pk=vid)


@pytest.mark.parametrize("path", ["/api/vaults/{vid}", "/api/workspaces/connect/vaults", "/api/vaults/{vid}/zk"])
def test_a_vault_read_does_not_grow_with_machines_and_agents(fleet, path):
    vault = _attached_to_connect(fleet)
    url = path.format(vid=vault.pk)
    _grow_vault(fleet, vault, machines=2, agents=2, tag="s")
    small = _read_queries(fleet, url)
    _grow_vault(fleet, vault, machines=6, agents=6, tag="l")
    large = _read_queries(fleet, url)
    print(f"{path}: {small} -> {large} queries")
    assert large - small <= 6, f"{path}: {small} queries at 3 boxes/3 agents, {large} at 9/9"


def test_a_keepers_work_does_not_grow_with_machines_and_agents(fleet):
    # The keeper's read (`/vault-keeper`) timed out on labs: for a workspace vault it lists
    # every served agent's endorsements, each with a fresh read of the fleet.
    vault = _attached_to_connect(fleet)
    url = f"/api/harness/runners/{fleet.runner.pk}/vault-keeper"
    _grow_vault(fleet, vault, machines=2, agents=2, tag="s", wrapped=False)
    small = _read_queries(fleet, url)
    _grow_vault(fleet, vault, machines=6, agents=6, tag="l", wrapped=False)
    large = _read_queries(fleet, url)
    print(f"keeper: {small} -> {large} queries")
    assert large - small <= 6, f"keeper work: {small} queries at 3 boxes/3 agents, {large} at 9/9"


# ---- a keeper's refusals of a changed vault key: display only (credentials/keeper_refusals.py) ----

def _jkt(priv) -> str:
    from apps.common import ecdh_es

    return ecdh_es.jkt(ref.jwk(priv.public_key()))


def _report(fleet, refusals, client=None):
    return (client or fleet.client).put(_keeper_url(fleet, "/refusals"), data={"refusals": refusals},
                                        content_type="application/json")


def _members_by_email(fleet, path="/api/agents/eva/vault/members"):
    return {m["email"]: m for m in fleet.client.get(path).json()["members"]}


def test_a_keepers_refusal_is_stored_and_shown_on_the_members_row(fleet):
    assert _enable(fleet).status_code == 200
    ed, priv = _editor_with_a_key(fleet, name="ed1")
    res = _report(fleet, [{"vault": "eva", "user_id": ed.pk, "reason": "key_changed",
                           "pinned_jkt": "OLDKEY", "current_jkt": _jkt(priv)}])
    assert res.status_code == 200 and res.json() == {"stored": 1}, res.content
    rows = _members_by_email(fleet)
    assert rows["ed1@dimagi.com"]["waiting_reason"] == "key_changed"
    assert rows["ed1@dimagi.com"]["key_jkt"] == _jkt(priv) and rows["ed1@dimagi.com"]["key_changed_at"]
    assert rows["jj@dimagi.com"]["waiting_reason"] is None and rows["jj@dimagi.com"]["key_jkt"] == ""
    # Display only: the person is pending exactly as before.
    assert ("member", str(ed.pk)) in {(t["kind"], t["target"]) for t in zk.pending_targets(fleet.agent)}


def test_unknown_vaults_people_and_reasons_are_dropped_silently(fleet):
    assert _enable(fleet).status_code == 200
    ed, priv = _editor_with_a_key(fleet, name="ed2")
    Agent.objects.create(slug="other", name="Other", workspace=fleet.ws, owner=fleet.user)  # this box keeps no key of it
    res = _report(fleet, [
        {"vault": "nope", "user_id": ed.pk, "reason": "key_changed", "current_jkt": _jkt(priv)},
        {"vault": "other", "user_id": ed.pk, "reason": "key_changed", "current_jkt": _jkt(priv)},
        {"vault": "eva", "user_id": 999999, "reason": "key_changed", "current_jkt": "x"},
        {"vault": "eva", "user_id": ed.pk, "reason": "bored", "current_jkt": _jkt(priv)},
        {"vault": "vault:00000000-0000-0000-0000-000000000000", "user_id": ed.pk, "reason": "pin_conflict",
         "current_jkt": _jkt(priv)},
    ])
    assert res.status_code == 200 and res.json() == {"stored": 0}
    assert not VaultKeeperRefusal.objects.exists()


def test_each_report_replaces_the_runners_set_and_an_empty_one_clears_it(fleet):
    assert _enable(fleet).status_code == 200
    ed, priv = _editor_with_a_key(fleet, name="ed3")
    row = {"vault": "eva", "user_id": str(ed.pk), "reason": "pin_conflict", "current_jkt": _jkt(priv)}
    assert _report(fleet, [row]).json() == {"stored": 1}
    first = VaultKeeperRefusal.objects.get()
    assert _report(fleet, [row]).json() == {"stored": 1}
    again = VaultKeeperRefusal.objects.get()
    assert again.first_seen_at == first.first_seen_at and again.last_seen_at >= first.last_seen_at
    assert _members_by_email(fleet)["ed3@dimagi.com"]["waiting_reason"] == "pin_conflict"
    assert _report(fleet, []).json() == {"stored": 0}
    assert not VaultKeeperRefusal.objects.exists()
    assert _members_by_email(fleet)["ed3@dimagi.com"]["waiting_reason"] is None


def test_a_not_pinned_refusal_shows_on_the_members_row_but_asks_nobody_to_confirm_a_key(fleet):
    """A keeper with no record of someone's key waits for a person to give them access
    once: shown on the vault's page, never on the confirm page or the person's own list,
    and never ahead of a changed key another keeper reported."""
    assert _enable(fleet).status_code == 200
    ed, priv = _editor_with_a_key(fleet, name="ed12")
    row = {"vault": "eva", "user_id": ed.pk, "reason": "not_pinned", "current_jkt": _jkt(priv)}
    assert _report(fleet, [row]).json() == {"stored": 1}
    assert _members_by_email(fleet)["ed12@dimagi.com"]["waiting_reason"] == "not_pinned"
    assert fleet.client.get(f"/api/w/connect/vault-waits/{ed.pk}").json()["vaults"] == []
    assert ("member", str(ed.pk)) in {(t["kind"], t["target"]) for t in zk.pending_targets(fleet.agent)}
    other = Runner.objects.create(name="other-keeper", kind=Runner.CLOUD, owner=fleet.user, workspace=fleet.ws)
    VaultKeeperRefusal.objects.create(runner=other, vault=VaultKeeperRefusal.objects.get().vault, user=ed,
                                      reason="key_changed", current_jkt=_jkt(priv),
                                      first_seen_at=timezone.now(), last_seen_at=timezone.now())
    assert _members_by_email(fleet)["ed12@dimagi.com"]["waiting_reason"] == "key_changed"


def test_a_refusal_is_stale_once_they_hold_a_copy_or_their_key_moved_on(fleet):
    assert _enable(fleet).status_code == 200
    ed, priv = _editor_with_a_key(fleet, name="ed4")
    assert _report(fleet, [{"vault": "eva", "user_id": ed.pk, "reason": "key_changed",
                            "current_jkt": "SOME-OTHER-KEY"}]).json() == {"stored": 1}
    assert _members_by_email(fleet)["ed4@dimagi.com"]["waiting_reason"] is None   # not their key now
    assert _report(fleet, [{"vault": "eva", "user_id": ed.pk, "reason": "key_changed",
                            "current_jkt": _jkt(priv)}]).json() == {"stored": 1}
    assert _members_by_email(fleet)["ed4@dimagi.com"]["waiting_reason"] == "key_changed"
    res = fleet.client.post("/api/agents/eva/vault/zk/wraps", data={"kv": 1, "wraps": [
        member_wrap(fleet, user=ed, pub=priv.public_key())]}, content_type="application/json")
    assert res.status_code == 200, res.content
    row = _members_by_email(fleet)["ed4@dimagi.com"]
    assert row["has_copy"] is True and row["waiting_reason"] is None


def test_a_workspace_vault_is_named_by_its_binding_id(fleet):
    assert _enable(fleet).status_code == 200
    vid, binding, _ = _ws_enabled(fleet, {"x": "y"})
    ed, priv = _editor_with_a_key(fleet, name="ed5")
    assert _report(fleet, [{"vault": binding, "user_id": ed.pk, "reason": "key_changed",
                            "current_jkt": _jkt(priv)}]).json() == {"stored": 1}
    assert _members_by_email(fleet, f"/api/vaults/{vid}")["ed5@dimagi.com"]["waiting_reason"] == "key_changed"
    # Only that vault: eva's own says nothing.
    assert _members_by_email(fleet)["ed5@dimagi.com"]["waiting_reason"] is None


def test_someone_who_started_over_with_a_new_key_is_inferred_without_a_report(fleet):
    assert _enable(fleet).status_code == 200
    ed, _ = _editor_with_a_key(fleet, name="ed6")
    assert _members_by_email(fleet)["ed6@dimagi.com"]["waiting_reason"] is None
    when = timezone.now()
    UserVaultKeyset.objects.filter(user=ed).update(replaced_at=when)
    row = _members_by_email(fleet)["ed6@dimagi.com"]
    assert row["waiting_reason"] == "key_changed" and row["key_changed_at"].startswith(str(when.date()))


def test_only_the_runner_itself_or_its_owner_reports(fleet):
    assert _enable(fleet).status_code == 200
    ed, priv = _editor_with_a_key(fleet, name="ed7")
    c = Client()
    c.force_login(ed)
    grant_step_up(c)
    res = _report(fleet, [{"vault": "eva", "user_id": ed.pk, "reason": "key_changed", "current_jkt": _jkt(priv)}],
                  client=c)
    assert res.status_code in (403, 404)
    assert not VaultKeeperRefusal.objects.exists()


# ---- the confirm page's read -------------------------------------------------------------------

def test_the_confirm_read_lists_every_vault_they_wait_in_with_who_can_grant(fleet):
    assert _enable(fleet).status_code == 200
    vid, binding, _ = _ws_enabled(fleet, {"x": "y"})
    ed, priv = _editor_with_a_key(fleet, name="ed8")
    UserVaultKeyset.objects.filter(user=ed).update(replaced_at=timezone.now())
    assert _report(fleet, [{"vault": "eva", "user_id": ed.pk, "reason": "key_changed", "pinned_jkt": "OLDKEY",
                            "current_jkt": _jkt(priv)}]).json() == {"stored": 1}
    body = fleet.client.get(f"/api/w/connect/vault-waits/{ed.pk}").json()
    assert body["email"] == "ed8@dimagi.com" and body["key_jkt"] == _jkt(priv) and body["replaced"] is True
    assert body["confirm_url"].endswith(f"/w/connect/people/{ed.pk}/confirm-vault-key")
    rows = {r["name"]: r for r in body["vaults"]}
    assert set(rows) == {"eva", "Shared"}
    assert rows["eva"]["reported"] is True and rows["eva"]["pinned_jkts"] == ["OLDKEY"]
    assert rows["eva"]["can_grant"] is True and rows["eva"]["granters"] == ["jj@dimagi.com"]
    assert rows["Shared"]["kind"] == "workspace" and rows["Shared"]["vault_id"] == vid
    # The person sees their own, from anywhere.
    c = Client()
    c.force_login(ed)
    mine = c.get("/api/vault-waits/mine").json()
    assert {r["name"] for r in mine["vaults"]} == {"eva", "Shared"}
    assert all(r["can_grant"] is False for r in mine["vaults"])
    assert mine["confirm_url"].endswith(f"/people/{ed.pk}/confirm-vault-key")


def test_the_confirm_read_shows_nothing_to_someone_who_manages_none_and_404s_outsiders(fleet):
    assert _enable(fleet).status_code == 200
    ed, _ = _editor_with_a_key(fleet, name="ed9")
    UserVaultKeyset.objects.filter(user=ed).update(replaced_at=timezone.now())
    other, _ = _editor_with_a_key(fleet, name="ed10")   # a member of eva's vault, not an admin
    c = Client()
    c.force_login(other)
    res = c.get(f"/api/w/connect/vault-waits/{ed.pk}")
    assert res.status_code == 200 and res.json()["vaults"] == []
    stranger = get_user_model().objects.create_user(username="x", email="x@else.org")
    elsewhere = Workspace.objects.create(slug="else", display_name="Else", created_by=stranger)
    WorkspaceMembership.objects.create(workspace=elsewhere, user=stranger, role=WorkspaceMembership.OWNER)
    c.force_login(stranger)
    assert c.get(f"/api/w/else/vault-waits/{ed.pk}").status_code == 404


# ---- the holders' email --------------------------------------------------------------------------

def test_a_keeper_reported_key_change_mails_the_holders_at_once_with_the_confirm_page(fleet, mailoutbox, django_capture_on_commit_callbacks):

    assert _enable(fleet).status_code == 200
    ed, priv = _editor_with_a_key(fleet, name="ed11")
    assert _report(fleet, [{"vault": "eva", "user_id": ed.pk, "reason": "key_changed",
                            "current_jkt": _jkt(priv)}]).json() == {"stored": 1}
    assert _sweep(django_capture_on_commit_callbacks, timezone.now()) >= 1        # no grace period
    [msg] = [m for m in mailoutbox if "ed11@dimagi.com" in m.subject]
    assert "Is it really ed11@dimagi.com?" in msg.subject
    assert f"/w/connect/people/{ed.pk}/confirm-vault-key" in msg.body
    assert "check first" in msg.body and "do not confirm" in msg.body


# ---- a keeper's rotation, after a fleet's approval ended ---------------------------------

def test_a_vault_marked_for_rotation_is_rotated_by_a_keeper_without_the_fleet(fleet):
    from apps.agents.models import Vault
    from apps.harness import fleet_charters

    assert _enable(fleet).status_code == 200
    # Nothing due: a keeper may not rotate on its own say-so.
    body = {"new_kv": 2, "wraps": [member_wrap(fleet, kv=2)], "values": zk_values(fleet, PLAIN, kv=2)}
    res = fleet.client.post(_keeper_url(fleet, "/eva/rotate"), data=body, content_type="application/json")
    assert res.status_code == 409 and res.json()["error"] == "zk_no_rotation_due"

    assert fleet_charters.rotate_away("connect", fleet.device.ecdh_jkt) == 1
    [work] = fleet.client.get(_keeper_url(fleet)).json()["agents"]
    rot = work["rotate"]
    assert rot["leave_out"] == [fleet.device.ecdh_jkt] and rot["path"].endswith("/eva/rotate")
    assert set(rot["values"]) == set(PLAIN) and {w["kind"] for w in rot["wraps"]} == {"member", "device"}

    nvk = os.urandom(32)
    pins = ref.encrypt_value(nvk, _aid(fleet), "~keeper-pins", 2, "{}", os.urandom(12))
    body = {"new_kv": 2, "wraps": [member_wrap(fleet, kv=2, vk=nvk)],
            "values": zk_values(fleet, PLAIN, kv=2, vk=nvk), "pins": pins}
    res = fleet.client.post(_keeper_url(fleet, "/eva/rotate"), data=body, content_type="application/json")
    assert res.status_code == 200, res.content
    fleet.agent.refresh_from_db()
    v = Vault.objects.get(agent=fleet.agent)
    assert fleet.agent.zk_kv == 2 and v.keeper_rotate == [] and v.keeper_pins_kv == 2
    # The fleet's machine holds nothing of the new key, and now waits like anyone new.
    assert not AgentVaultWrap.objects.filter(agent=fleet.agent, kv=2, kind="device").exists()


def test_a_keeper_rotation_must_leave_the_person_a_copy(fleet):
    from apps.harness import fleet_charters

    assert _enable(fleet).status_code == 200
    fleet_charters.rotate_away("connect", fleet.device.ecdh_jkt)
    nvk = os.urandom(32)
    body = {"new_kv": 2, "wraps": [device_wrap(fleet, kv=2, vk=nvk)], "values": zk_values(fleet, PLAIN, kv=2, vk=nvk)}
    res = fleet.client.post(_keeper_url(fleet, "/eva/rotate"), data=body, content_type="application/json")
    assert res.status_code == 422 and res.json()["error"] == "zk_caller_wrap_required"


def test_a_persons_rotation_that_drops_the_fleet_settles_the_mark(fleet):
    from apps.agents.models import Vault
    from apps.harness import fleet_charters

    assert _enable(fleet).status_code == 200
    fleet_charters.rotate_away("connect", fleet.device.ecdh_jkt)
    nvk = os.urandom(32)
    # A person's rotation must re-wrap the machine (it still serves eva), so the mark stays.
    res = fleet.client.post(f"{ZK}/rotate", data={"new_kv": 2, "wraps": [
        member_wrap(fleet, kv=2, vk=nvk), device_wrap(fleet, kv=2, vk=nvk), recovery_wrap(fleet, kv=2, vk=nvk)],
        "values": zk_values(fleet, PLAIN, kv=2, vk=nvk)}, content_type="application/json")
    assert res.status_code == 200, res.content
    assert Vault.objects.get(agent=fleet.agent).keeper_rotate == [fleet.device.ecdh_jkt]


def test_pending_members_carry_their_role_for_the_record(fleet):
    assert _enable(fleet).status_code == 200
    user, _ = _editor_with_a_key(fleet)
    [work] = fleet.client.get(_keeper_url(fleet)).json()["agents"]
    [p] = work["pending"]
    assert p["role"] in ("member", "admin", "owner") and p["target"] == str(user.pk)


# ---- key succession: a new vault key the old one vouches for ---------------------------------

def _p1363(priv, msg: str) -> str:
    from cryptography.hazmat.primitives import hashes as _h
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    r, s = decode_dss_signature(priv.sign(msg.encode(), ec.ECDSA(_h.SHA256())))
    return ref.b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def _new_key(fleet, *, signer=None, issued_at=None, agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 14) Chrome/131.0"):
    from apps.common import ecdh_es

    new = ec.generate_private_key(ec.SECP256R1())
    body = {"public_jwk": ref.jwk(new.public_key()), "seals": fleet.keyset.seals, "replace": True}
    if signer is not None:
        at = issued_at or timezone.now().isoformat()
        msg = zk.succession_msg(fleet.user.pk, ecdh_es.jkt(fleet.keyset.public_jwk),
                                ecdh_es.jkt(body["public_jwk"]), at)
        body["succession"] = {"issued_at": at, "sig": _p1363(signer, msg)}
    grant_step_up(fleet.client)
    res = fleet.client.put("/api/vault/keyset", body, content_type="application/json", HTTP_USER_AGENT=agent)
    assert res.status_code == 200, res.content
    return new, res.json()


def test_a_new_key_the_old_one_signed_for_is_a_succession_not_a_fresh_start(fleet):
    from apps.agents.credentials import vault_keeper as cw_keeper
    from apps.agents.credentials import vault_members

    old_jwk = dict(fleet.keyset.public_jwk)
    _, out = _new_key(fleet, signer=fleet.member_priv)
    ks = UserVaultKeyset.objects.get(user=fleet.user)
    assert ks.replaced_at is None                      # nothing for an admin to confirm
    [link] = ks.successions
    assert link["old_jwk"] == old_jwk and link["user_id"] == str(fleet.user.pk)
    assert out["successions"] == [link]
    assert ks.key_setup["how"] == "succession" and ks.key_setup["browser"] == "Chrome on macOS"
    # Keepers are handed the link with their work for the vault the person is in.
    vault = vault_members.vault_for_agent(fleet.agent)
    assert cw_keeper.successions_of(vault) == {str(fleet.user.pk): [link]}


@pytest.mark.parametrize("how", ["other_key", "stale", "none"])
def test_a_new_key_without_a_good_succession_is_a_fresh_start(fleet, how):
    signer = {"other_key": ec.generate_private_key(ec.SECP256R1()), "stale": fleet.member_priv, "none": None}[how]
    at = (timezone.now() - dt.timedelta(hours=1)).isoformat() if how == "stale" else None
    _new_key(fleet, signer=signer, issued_at=at)
    ks = UserVaultKeyset.objects.get(user=fleet.user)
    assert ks.replaced_at is not None and ks.successions == []
    assert ks.key_setup["how"] == "fresh" and ks.key_setup["seal"] == "passkey"


def test_the_confirm_page_says_how_a_fresh_key_was_set_up(fleet):
    from apps.agents.credentials import keeper_refusals

    _new_key(fleet)
    setup = keeper_refusals.person_key(fleet.user)["setup"]
    assert setup.startswith("a fresh start (they could not open their old key), sealed with a passkey, "
                            "in Chrome on macOS, on ")


def test_adding_a_passkey_keeps_the_same_vault_key(fleet):
    before = dict(fleet.keyset.public_jwk)
    second = _add_passkey(fleet.user, "second")
    scalar = fleet.member_priv.private_numbers().private_value.to_bytes(32, "big")
    seal = ref.seal_user_key(scalar, str(fleet.user.pk), second.credential_id, os.urandom(32), os.urandom(16),
                             os.urandom(12))
    grant_step_up(fleet.client)
    res = fleet.client.put("/api/vault/keyset", {"public_jwk": before, "seals": [*fleet.keyset.seals, seal]},
                           content_type="application/json")
    assert res.status_code == 200, res.content
    ks = UserVaultKeyset.objects.get(user=fleet.user)
    assert ks.public_jwk == before and ks.replaced_at is None and ks.successions == []


def test_an_empty_refusals_report_clears_without_working_out_the_held_vaults(fleet, monkeypatch):
    """The common report is empty: clearing needs no read of the vaults this box keeps."""
    from apps.agents.credentials import keeper_refusals

    assert _enable(fleet).status_code == 200
    ed, priv = _editor_with_a_key(fleet, name="ed9")
    row = {"vault": "eva", "user_id": str(ed.pk), "reason": "pin_conflict", "current_jkt": _jkt(priv)}
    assert _report(fleet, [row]).json() == {"stored": 1}
    monkeypatch.setattr(keeper_refusals, "_held_vaults", lambda runner: pytest.fail("read the held vaults"))
    assert _report(fleet, []).json() == {"stored": 0}
    assert not VaultKeeperRefusal.objects.exists()


# ---- every vault I manage where someone waits (GET /api/vault-grants/mine) ----------------------
# The read behind the one-passkey "Grant every pending" page. Each row's `pending` is exactly what
# the vault's own Grant pending wraps to (`GET …/vault/zk`'s `pending`), so the page can never grant
# more than the per-vault button would.

MINE = "/api/vault-grants/mine"


def _rows(client) -> dict:
    res = client.get(MINE)
    assert res.status_code == 200, res.content
    return {r["name"]: r for r in res.json()["vaults"]}


def test_a_vault_whose_machine_waits_is_listed_with_exactly_its_pending(fleet):
    # The first key went to me alone: the machine that read the kv-0 values now waits.
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    row = _rows(fleet.client)["eva"]
    assert row["kind"] == "agent" and row["agent"] == "eva" and row["kv"] == 1
    assert row["can_grant"] is True and row["reason"] == "" and row["granters"] == ["jj@dimagi.com"]
    assert row["pending"] == fleet.client.get(ZK).json()["pending"]
    assert [(p["kind"], p["target"]) for p in row["pending"]] == [("device", str(fleet.device.pk))]


def test_nothing_is_listed_once_everyone_holds_a_copy(fleet):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    res = fleet.client.post(f"{ZK}/wraps", data={"kv": 1, "wraps": [device_wrap(fleet)]},
                            content_type="application/json")
    assert res.status_code == 200, res.content
    assert _rows(fleet.client) == {}


def test_a_vault_with_no_key_yet_is_not_listed(fleet):
    # kv 0: every value is sealed to every reader, so nobody waits.
    assert _rows(fleet.client) == {}


def test_a_manager_without_a_copy_is_told_why_and_who_can(fleet):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    other = get_user_model().objects.create_user(username="ow", email="ow@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet.ws, user=other, role=WorkspaceMembership.OWNER)
    _make_keyset(other, _add_passkey(other, "ow-cred").credential_id)
    c = Client()
    c.force_login(other)
    grant_step_up(c)
    row = _rows(c)["eva"]
    assert row["can_grant"] is False and row["reason"] == "no_copy" and row["granters"] == ["jj@dimagi.com"]
    # The owner, holding a copy, sees the new owner waiting too.
    mine = _rows(fleet.client)["eva"]
    assert {(p["kind"], p["target"]) for p in mine["pending"]} == {
        ("device", str(fleet.device.pk)), ("member", str(other.pk))}


def test_a_member_who_does_not_manage_the_vault_sees_nothing(fleet):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    ed, _ = _editor_with_a_key(fleet, name="edg")
    c = Client()
    c.force_login(ed)
    assert _rows(c) == {}


def test_a_workspace_vault_with_someone_waiting_is_listed(fleet):
    vid = _ws_vault(fleet)
    assert fleet.client.post(f"/api/vaults/{vid}/attachments", data={"agent": "eva"},
                             content_type="application/json").status_code == 200
    binding, vk = fleet.client.get(f"/api/vaults/{vid}/zk").json()["agent_id"], os.urandom(32)
    mem = {"kind": "member", "target": str(fleet.user.pk), "wrap": ref.wrap_ecdh_es(
        vk, fleet.member_priv.public_key(), ref.member_info(binding, 1, str(fleet.user.pk)),
        ec.generate_private_key(ec.SECP256R1()), os.urandom(12))}
    rec = {"kind": "recovery", "target": None,
           "wrap": ref.wrap_recovery(vk, binding, 1, os.urandom(32), os.urandom(16), os.urandom(12))}
    res = fleet.client.post(f"/api/vaults/{vid}/zk/enable", content_type="application/json",
                            data={"kv": 1, "wraps": [mem, rec], "values": []})
    assert res.status_code == 200, res.content
    row = _rows(fleet.client)["Shared"]
    assert row["kind"] == "workspace" and row["vault_id"] == vid and row["agent"] is None
    assert row["can_grant"] is True
    assert row["pending"] == fleet.client.get(f"/api/vaults/{vid}/zk").json()["pending"]
    assert [p["kind"] for p in row["pending"]] == ["device"]


def test_it_needs_a_signed_in_person():
    assert Client().get(MINE).status_code in (401, 403)


def test_the_page_address_is_personal_and_on_the_public_base_url(settings):
    from apps.agents.credentials import grant_waits

    settings.CANOPY_PUBLIC_BASE_URL = "https://labs.example.org/canopy/"
    assert grant_waits.grants_url() == "https://labs.example.org/canopy/settings/vault-grants"



def _more_agents(f, n: int) -> None:
    """`n` more agents of the same workspace and runner, each with a key I hold a copy of
    and the same machine waiting."""
    for i in range(n):
        a = Agent.objects.create(slug=f"extra-{i}", name=f"Extra {i}", workspace=f.ws, owner=f.user,
                                 runtime_secrets=[])
        editors_run(a)
        RunnerAssignment.objects.create(agent=a, runner=f.runner, rank=0)
        Agent.objects.filter(pk=a.pk).update(zk_kv=1)
        AgentVaultWrap.objects.create(agent=a, kv=1, kind="member", user=f.user, wrap=member_wrap(f)["wrap"])


def test_the_list_reads_the_same_whatever_the_number_of_vaults(fleet):
    # A person who manages many vaults is shown them all in a fixed number of reads: each
    # vault's members, pending targets and key holders were read one vault at a time.
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    with CaptureQueriesContext(connection) as one:
        assert set(_rows(fleet.client)) == {"eva"}
    _more_agents(fleet, 6)
    with CaptureQueriesContext(connection) as seven:
        rows = _rows(fleet.client)
    assert sorted(rows) == ["eva"] + [f"extra-{i}" for i in range(6)]
    assert all(r["can_grant"] and [p["target"] for p in r["pending"]] == [str(fleet.device.pk)]
               for r in rows.values())
    assert len(seven.captured_queries) <= len(one.captured_queries) + 1


# ---- a grant's own cost --------------------------------------------------------------

def test_a_grant_carries_its_vouches_in_the_same_request(fleet):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    vouch = _endorse_device(fleet, fleet.device, fleet.ecdh, fleet.member_priv, fleet.user)
    res = fleet.client.post(f"{ZK}/wraps", content_type="application/json",
                            data={"kv": 1, "wraps": [device_wrap(fleet)], "endorsements": [vouch]})
    assert res.status_code == 200, res.content
    assert AgentVaultEndorsement.objects.filter(agent=fleet.agent, kind="device",
                                                target=fleet.device.ecdh_jkt).exists()


def test_a_vouch_that_does_not_verify_leaves_the_grant_standing(fleet):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    vouch = {**_endorse_device(fleet, fleet.device, fleet.ecdh, fleet.member_priv, fleet.user), "sig": "AAAA"}
    res = fleet.client.post(f"{ZK}/wraps", content_type="application/json",
                            data={"kv": 1, "wraps": [device_wrap(fleet)], "endorsements": [vouch]})
    assert res.status_code == 200, res.content
    assert AgentVaultWrap.objects.filter(agent=fleet.agent, kind="device", device_key=fleet.device).exists()
    assert not AgentVaultEndorsement.objects.filter(agent=fleet.agent, kind="device").exists()


def test_every_sealed_form_is_listed_for_settling(fleet):
    from apps.agents.credentials import zk as zk_mod

    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    for name, prefix in (("a", "zks1:"), ("b", "zks2:"), ("c", "zks3:")):
        AgentCredential.objects.update_or_create(agent=fleet.agent, name=name, defaults={"value_zk": prefix + "x"})
    assert {"a", "b", "c"} <= set(zk_mod.state(fleet.agent)["sealed"])


def test_a_vault_another_write_holds_answers_busy_not_a_wait(monkeypatch):
    from django.db import OperationalError

    from apps.agents.credentials import vault_engine
    from apps.agents.credentials.zk import ZkError

    class Busy(Exception):
        sqlstate = "55P03"

    class Rows:
        def select_for_update(self):
            return self

        def get(self, pk):
            try:
                raise Busy
            except Busy as cause:
                raise OperationalError("canceling statement due to lock timeout") from cause

    with pytest.raises(ZkError) as exc:
        vault_engine.lock_row(SimpleNamespace(objects=Rows()), 1)
    assert (exc.value.status, exc.value.code) == (409, "zk_vault_busy")
