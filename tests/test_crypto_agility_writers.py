"""Crypto agility, phase 3 (writers): the algorithm is chosen per recipient from the policy
and the keys it holds; canopy-web's own seals become zks3 when a recipient has an RSA key and
every machine reads zk-v3 (the vault-v3 CLI minimum); a wrap or entry to a recipient that has
an RSA key is never P-256 once the downgrade guard is on (docs/design/crypto-agility.md
§ Mixed recipient sets, § Rollout).
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding

from apps.agents.credentials import vault_engine, zk, zk_endorse, zk_seal
from apps.agents.credentials.zk import ZkError
from apps.agents.models import AgentCredential
from apps.common import crypto_policy
from apps.common import crypto_registry as reg
from apps.harness import canopy_release
from apps.harness.models import Runner, RunnerDeviceKey
from apps.passkeys.models import UserVaultKeyset
from apps.system import crypto_coverage
from tests.fixtures.crypto_agility import I, RSA_DEVICE_JWK, RSA_USER_JWK, v3, zk_world

pytestmark = pytest.mark.django_db

world = zk_world
OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
RSA_USER = serialization.load_der_private_key(reg.unb64u(I["rsa_user_pkcs8_b64u"]), None)
RSA_DEVICE = serialization.load_der_private_key(reg.unb64u(I["rsa_device_pkcs8_b64u"]), None)


def _cli(runner, version: str | None) -> None:
    Runner.objects.filter(pk=runner.pk).update(health={"canopy_version": version} if version else {})


def _person_rsa(w) -> None:
    ks = UserVaultKeyset.objects.get(user=w.user)
    ks.rsa_public_jwk, ks.rsa_kid = RSA_USER_JWK, I["rsa_user_kid"]
    ks.rsa_binding = v3.rsa_binding(w.member_priv, str(w.user.pk), RSA_USER_JWK)
    ks.rsa_stash = {"alg": "scalar-hkdf", "n": "x", "ct": "y"}
    ks.save()


def _machine_rsa(w) -> RunnerDeviceKey:
    dk = RunnerDeviceKey.objects.get(pk=w.device.pk)
    dk.rsa_public_jwk, dk.rsa_kid = RSA_DEVICE_JWK, I["rsa_device_kid"]
    dk.rsa_approved_at, dk.rsa_approved_by = dk.ecdh_approved_at, w.user
    dk.save()
    return dk


def _entries(value: str) -> list[dict]:
    return json.loads(reg.unb64u(value[5:]))["r"]


# ── the registry's writer ─────────────────────────────────────────────────────────────


def test_the_server_writer_round_trips_through_the_registry_for_both_algs():
    info, aad = "canopy-vault/v3/x|rsa-oaep-4096", b"aad"
    env = reg.seal_envelope(reg.RSA_OAEP_4096, b"secret", RSA_USER_JWK, info=info, aad=aad)
    keys = reg.KeyOps(jwk=RSA_USER_JWK, decrypt=lambda wk: RSA_USER.decrypt(wk, OAEP))
    assert reg.open_envelope(env, info=info, aad=aad, keys=keys) == b"secret"
    q = ec.generate_private_key(ec.SECP256R1())
    q_jwk = v3.ec_jwk(q.public_key())
    env = reg.seal_envelope(reg.ECDH_ES, b"secret", q_jwk, info="i", aad=aad)
    keys = reg.KeyOps(jwk=q_jwk, derive=lambda epk: q.exchange(ec.ECDH(), reg.ec_public(epk)))
    assert reg.open_envelope(env, info="i", aad=aad, keys=keys) == b"secret"
    with pytest.raises(reg.ShapeError):
        reg.seal_envelope(reg.RSA_OAEP_4096, b"s", q_jwk, info="i", aad=aad)  # an RSA wrap to a P-256 key


# ── the vault-v3 CLI minimum ───────────────────────────────────────────────────────────


def test_reads_vault_v3_follows_the_reported_cli():
    assert canopy_release.VAULT_V3_MIN_CLI == "0.2.988"
    assert canopy_release.reads_vault_v3({"canopy_version": "0.2.988"})
    assert canopy_release.reads_vault_v3({"canopy_version": "0.3.0"})
    assert not canopy_release.reads_vault_v3({"canopy_version": "0.2.987"})
    assert not canopy_release.reads_vault_v3({})  # unknown is not assumed to read it
    assert canopy_release.reads_vault_v3({"checks": [{"name": "canopy.cli", "detail": "canopy 0.2.990"}]})


# ── canopy-web's own seals ─────────────────────────────────────────────────────────────


def test_a_server_seal_is_zks3_with_an_alg_per_recipient_when_every_machine_reads_v3(world):
    _person_rsa(world)
    _cli(world.runner, "0.2.988")
    value = zk_seal.seal_for_agent(world.agent, "gog-token", "minted")
    assert value.startswith("zks3:") and zk_seal.check_sealed_value(value) == value
    by_kind = {e["kind"]: e for e in _entries(value)}
    assert by_kind["member"]["alg"] == "rsa-oaep-4096" and by_kind["device"]["alg"] == "ecdh-es"
    assert by_kind["device"]["target"] == world.device.ecdh_jkt  # a P-256 machine is named by its ECDH key
    opened = zk_seal.open_for(value, agent_id=str(world.agent.pk), name="gog-token", kv=0, kind="member",
                              target=str(world.user.pk), decrypt=lambda wk: RSA_USER.decrypt(wk, OAEP),
                              own_jwk=RSA_USER_JWK)
    assert opened == "minted"


def test_a_machine_with_an_approved_rsa_key_gets_an_rsa_entry_named_by_its_kid(world):
    _cli(world.runner, "0.2.990")
    dk = _machine_rsa(world)
    value = zk_seal.seal_for_agent(world.agent, "gog-token", "minted")
    (device,) = [e for e in _entries(value) if e["kind"] == "device"]
    assert device["alg"] == "rsa-oaep-4096" and device["target"] == I["rsa_device_kid"]
    assert zk_seal.open_for(value, agent_id=str(world.agent.pk), name="gog-token", kv=0, kind="device",
                            target=I["rsa_device_kid"], decrypt=lambda wk: RSA_DEVICE.decrypt(wk, OAEP),
                            own_jwk=RSA_DEVICE_JWK) == "minted"
    # It reads what was sealed to its RSA key: not a machine still waiting at kv 0.
    AgentCredential.objects.create(agent=world.agent, name="gog-token", value_zk=value, kv=0)
    assert not zk.device_waits(world.agent, dk)


def test_a_machine_whose_cli_cannot_read_zks3_keeps_the_value_zks1(world):
    _person_rsa(world)
    _cli(world.runner, "0.2.900")
    assert zk_seal.seal_for_agent(world.agent, "gog-token", "minted").startswith("zks1:")
    _cli(world.runner, None)
    assert zk_seal.seal_for_agent(world.agent, "gog-token", "minted").startswith("zks1:")


def test_with_nobody_holding_rsa_the_seal_is_zks1_as_before(world):
    _cli(world.runner, "0.2.988")
    assert zk_seal.seal_for_agent(world.agent, "gog-token", "minted").startswith("zks1:")


# ── what a writer is told ──────────────────────────────────────────────────────────────


def test_targets_and_recipients_carry_the_policy_list_and_whether_the_cli_reads_v3(world):
    _cli(world.runner, "0.2.988")
    _person_rsa(world)
    state = zk.state(world.agent)
    pending = {t["kind"]: t for t in state["pending"]}
    assert pending["member"]["kem_algs"] == ["rsa-oaep-4096", "ecdh-es"]
    assert pending["device"]["kem_algs"] == ["rsa-oaep-4096", "ecdh-es"] and pending["device"]["reads_v3"] is True
    rs = {r["kind"]: r for r in zk_endorse.recipients(world.agent)}
    assert rs["device"]["reads_v3"] is True and rs["member"]["kem_algs"][0] == "rsa-oaep-4096"
    res = world.client.get("/api/vault/keyset")
    assert res.json()["kem_algs"] == ["rsa-oaep-4096", "ecdh-es"]
    res = world.client.get("/api/agents/eva/vault/zk")
    assert {t["kind"]: t for t in res.json()["pending"]}["device"]["reads_v3"] is True


# ── the write gates: RSA where it can be, and never a downgrade ─────────────────────────


def test_an_rsa_wrap_is_checked_against_the_recipients_rsa_key(world):
    _person_rsa(world)
    ks = UserVaultKeyset.objects.get(user=world.user)
    info = v3.member_info(str(world.agent.pk), 1, str(world.user.pk))
    wrap = v3.wrap_vk(os.urandom(32), RSA_USER_JWK, info, os.urandom(12))
    assert vault_engine.check_wrap_for(wrap, ks.public_jwk, crypto_policy.PERSON, "w",
                                       rsa_jwk=vault_engine.member_rsa(ks))["alg"] == "rsa-oaep-4096"
    # No RSA key on file: an RSA wrap cannot be made to the P-256 key.
    with pytest.raises(ZkError) as e:
        vault_engine.check_wrap_for(wrap, ks.public_jwk, crypto_policy.PERSON, "w")
    assert e.value.code == "zk_wrong_key_alg"


def test_the_downgrade_guard_refuses_a_p256_wrap_to_an_rsa_holder(world, settings):
    _person_rsa(world)
    dk = _machine_rsa(world)
    ks = UserVaultKeyset.objects.get(user=world.user)
    member_ec = v3.seal_envelope("ecdh-es", os.urandom(32), ks.public_jwk, "canopy-vault/v1/wrap-member|x", b"",
                                 os.urandom(12), ephemeral=ec.generate_private_key(ec.SECP256R1()))
    device_ec = v3.seal_envelope("ecdh-es", os.urandom(32), dk.ecdh_public_jwk, "canopy-vault/v1/wrap-device|x", b"",
                                 os.urandom(12), ephemeral=ec.generate_private_key(ec.SECP256R1()))
    # Off by default (the CLI writes only P-256 until it writes RSA): accepted.
    assert vault_engine.check_wrap_for(member_ec, ks.public_jwk, crypto_policy.PERSON, "w",
                                       rsa_jwk=vault_engine.member_rsa(ks))
    settings.CRYPTO_REFUSE_DOWNGRADE = True
    for wrap, jwk, principal, rsa in ((member_ec, ks.public_jwk, crypto_policy.PERSON, vault_engine.member_rsa(ks)),
                                      (device_ec, dk.ecdh_public_jwk, crypto_policy.device_principal(dk),
                                       vault_engine.device_rsa(dk))):
        with pytest.raises(ZkError) as e:
            vault_engine.check_wrap_for(wrap, jwk, principal, "w", rsa_jwk=rsa)
        assert e.value.code == "crypto_downgrade_refused"
    # A recipient with no RSA key still takes P-256.
    UserVaultKeyset.objects.filter(user=world.user).update(rsa_kid="", rsa_public_jwk={})
    ks.refresh_from_db()
    assert vault_engine.check_wrap_for(member_ec, ks.public_jwk, crypto_policy.PERSON, "w",
                                       rsa_jwk=vault_engine.member_rsa(ks))


def _value(v: str):
    return SimpleNamespace(name="gog-token", value_zk=v, expect=None)


def test_the_downgrade_guard_on_sealed_values_allows_zks1_only_for_an_old_cli(world, settings):
    _person_rsa(world)
    settings.CRYPTO_REFUSE_DOWNGRADE = True
    _cli(world.runner, "0.2.900")
    zks1 = zk_seal.seal_for_agent(world.agent, "gog-token", "minted")
    assert zks1.startswith("zks1:")
    assert zk.set_values(world.agent, kv=0, values=[_value(zks1)], user=world.user) == ["gog-token"]
    # Once the machine reads zk-v3, a zks1 to the RSA holder is a downgrade.
    _cli(world.runner, "0.2.988")
    with pytest.raises(ZkError) as e:
        zk.set_values(world.agent, kv=0, values=[_value(zks1)], user=world.user)
    assert e.value.code == "crypto_downgrade_refused"
    zks3 = zk_seal.seal_for_agent(world.agent, "gog-token", "minted")
    assert zk.set_values(world.agent, kv=0, values=[_value(zks3)], user=world.user) == ["gog-token"]
    # A zks3 whose entry to the RSA holder is P-256 is refused outright.
    ks = UserVaultKeyset.objects.get(user=world.user)
    p256 = zk_seal.seal_to_v3("minted", agent_id=str(world.agent.pk), name="gog-token", kv=0, recipients=[
        ("member", str(world.user.pk), ks.public_jwk, "ecdh-es"),
        ("device", world.device.ecdh_jkt, world.device.ecdh_public_jwk, "ecdh-es")])
    with pytest.raises(ZkError) as e:
        zk.set_values(world.agent, kv=0, values=[_value(p256)], user=world.user)
    assert e.value.code == "crypto_downgrade_refused"


def test_a_zks3_entry_to_a_machines_rsa_kid_is_a_known_recipient(world):
    _cli(world.runner, "0.2.988")
    _machine_rsa(world)
    value = zk_seal.seal_for_agent(world.agent, "gog-token", "minted")
    assert zk.set_values(world.agent, kv=0, values=[_value(value)], user=world.user) == ["gog-token"]


def test_coverage_counts_runners_by_whether_their_cli_reads_v3(world):
    _cli(world.runner, "0.2.900")
    assert crypto_coverage.report()["rsa"]["runners"] == {"reads_v3": 0, "older": 1, "unknown": 0}
    _cli(world.runner, "0.2.988")
    assert crypto_coverage.report()["rsa"]["runners"]["reads_v3"] == 1
