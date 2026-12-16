"""Crypto agility, phase 3 (writers), for the values sealed outside an agent's vault key:
delegated credentials (sealed by canopy-web, re-sealed by a keeper), sealed AWS keys and
sessions (sealed in a person's browser) and chat secrets (sealed in the sharer's browser).
Each is `zks3` with an alg per recipient when one has an RSA key and every machine reads zk-v3,
else `zks1`; a machine is named by the key its entry is sealed to (its ECDH thumbprint or its
RSA kid); and every write passes the same gates (`check_sealed_value`, the downgrade guard)
(docs/architecture/vault-crypto.md § Writers).

The RSA keys are the zk-v3 vectors' (fixed): nothing here generates one.
"""
from __future__ import annotations

import json

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding

from apps.agents import aws_sealed
from apps.agents.credentials import accounts, vault_engine, zk_seal
from apps.agents.credentials.zk import ZkError
from apps.agents.models import AgentAwsRoleRequest, AgentCredential, AwsSealedKey, VaultEntryAccount
from apps.canopy_sessions import secrets as chat_secrets
from apps.canopy_sessions.models import RunnerBinding, Session, SessionSecret
from apps.common import crypto_registry as reg
from apps.harness.models import Runner, RunnerDeviceKey
from apps.passkeys.models import UserVaultKeyset
from apps.system import crypto_coverage
from tests.fixtures.crypto_agility import RSA_DEVICE_JWK, RSA_USER_JWK, I, add_machine, v3, zk_world

pytestmark = pytest.mark.django_db

world = zk_world
OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
RSA_USER = serialization.load_der_private_key(reg.unb64u(I["rsa_user_pkcs8_b64u"]), None)
RSA_DEVICE = serialization.load_der_private_key(reg.unb64u(I["rsa_device_pkcs8_b64u"]), None)
KID = I["rsa_device_kid"]


def _cli(runner, version: str | None) -> None:
    Runner.objects.filter(pk=runner.pk).update(health={"canopy_version": version} if version else {})


def _person_rsa(w) -> None:
    ks = UserVaultKeyset.objects.get(user=w.user)
    ks.rsa_public_jwk, ks.rsa_kid = RSA_USER_JWK, I["rsa_user_kid"]
    ks.rsa_binding = v3.rsa_binding(w.member_priv, str(w.user.pk), RSA_USER_JWK)
    ks.save()


def _machine_rsa(w) -> RunnerDeviceKey:
    dk = RunnerDeviceKey.objects.get(pk=w.device.pk)
    dk.rsa_public_jwk, dk.rsa_kid = RSA_DEVICE_JWK, KID
    dk.rsa_approved_at, dk.rsa_approved_by = dk.ecdh_approved_at, w.user
    dk.save()
    return dk


def _entries(value: str) -> dict[str, dict]:
    """A sealed value's entries by target."""
    return {e["target"]: e for e in json.loads(reg.unb64u(value[5:]))["r"]}


def _open_rsa_device(value: str, binding: str, name: str) -> str:
    return zk_seal.open_for(value, agent_id=binding, name=name, kv=0, kind="device", target=KID,
                            decrypt=lambda wk: RSA_DEVICE.decrypt(wk, OAEP), own_jwk=RSA_DEVICE_JWK)


# ── delegated credentials: canopy-web seals, a keeper re-seals ──────────────────────────


def _delegate(w, plaintext="ghp_token") -> AgentCredential:
    value, machines = accounts.seal(w.agent, "github-token", plaintext, w.user)
    assert "box" in machines
    return AgentCredential.objects.create(agent=w.agent, name="github-token", value_zk=value, kv=0,
                                          account=VaultEntryAccount.DELEGATED, delegated_by=w.user,
                                          provider="github")


def test_a_delegated_credential_is_zks3_with_an_alg_per_recipient(world):
    _cli(world.runner, "0.2.988")
    _person_rsa(world)
    dk = _machine_rsa(world)
    entry = _delegate(world)
    assert entry.value_zk.startswith("zks3:")
    by_target = _entries(entry.value_zk)
    assert {t: e["alg"] for t, e in by_target.items()} == {KID: "rsa-oaep-4096", str(world.user.pk): "rsa-oaep-4096"}
    assert _open_rsa_device(entry.value_zk, str(world.agent.pk), "github-token") == "ghp_token"
    # Named by its RSA kid, it is still THIS machine's: it is served, nobody waits, nothing is pruned.
    assert set(accounts.resolve_payload(world.agent, dk)) == {"github-token"}
    assert accounts.machines_that_can_open(entry) == ["box"]
    assert accounts.waiting_machines(entry, world.agent) == []
    assert accounts.prune(entry, world.agent) == []


def test_a_mixed_set_is_rsa_to_one_machine_and_p256_to_the_other(world):
    _machine_rsa(world)
    _cli(world.runner, "0.2.990")
    other, _ = add_machine(world, "cloud-2")
    _cli(other.runner, "0.2.988")
    entry = _delegate(world)
    algs = {t: e["alg"] for t, e in _entries(entry.value_zk).items() if e["kind"] == "device"}
    assert algs == {KID: "rsa-oaep-4096", other.ecdh_jkt: "ecdh-es"}


def test_a_machine_on_an_old_cli_keeps_the_delegated_credential_zks1(world):
    _person_rsa(world)
    _machine_rsa(world)
    other, _ = add_machine(world, "cloud-2")
    _cli(world.runner, "0.2.988")
    _cli(other.runner, "0.2.900")
    entry = _delegate(world)
    assert entry.value_zk.startswith("zks1:")
    assert {t for _, t in zk_seal.sealed_targets(entry.value_zk)} == {
        world.device.ecdh_jkt, other.ecdh_jkt, str(world.user.pk)}


def test_a_keeper_that_writes_p256_keeps_an_rsa_named_holder_by_its_ecdh_key(world, settings):
    """A keeper on a CLI that writes only P-256 (zks1) re-seals for a machine that waits. A
    holder whose entry names its RSA kid is offered among the waiting by its ECDH key, so the
    keeper keeps it; canopy-web compares per machine."""
    _cli(world.runner, "0.2.988")
    dk = _machine_rsa(world)
    _delegate(world)
    new, _ = add_machine(world, "cloud-2")
    _cli(new.runner, "0.2.988")
    (work,) = accounts.keeper_work(world.runner)
    assert set(work["waiting"]) == {new.ecdh_jkt, dk.ecdh_jkt}
    rows = {r["target"]: r for r in work["recipients"]}
    assert rows[dk.ecdh_jkt]["rsa_kid"] == KID and rows[dk.ecdh_jkt]["reads_v3"] is True
    assert rows[str(world.user.pk)]["kem_algs"][0] == "rsa-oaep-4096"
    # What that keeper writes: zks1 to both machines' ECDH keys (and the person's).
    ks = UserVaultKeyset.objects.get(user=world.user)
    zks1 = zk_seal.seal_to("ghp_token", agent_id=str(world.agent.pk), name="github-token", kv=0, recipients=[
        ("device", dk.ecdh_jkt, dk.ecdh_public_jwk), ("device", new.ecdh_jkt, new.ecdh_public_jwk),
        ("member", str(world.user.pk), ks.public_jwk)])
    # Dropping the RSA-named holder is refused, whatever name it went by.
    dropped = zk_seal.seal_to("ghp_token", agent_id=str(world.agent.pk), name="github-token", kv=0, recipients=[
        ("device", new.ecdh_jkt, new.ecdh_public_jwk), ("member", str(world.user.pk), ks.public_jwk)])
    with pytest.raises(ZkError) as e:
        accounts.reseal(world.agent, "github-token", value_zk=dropped, expect=work["expect"], runner=new.runner)
    assert e.value.code == "zk_not_a_holder"
    with pytest.raises(ZkError) as e:
        accounts.reseal(world.agent, "github-token", value_zk=dropped, expect=work["expect"], runner=world.runner)
    assert e.value.code == "zk_not_a_holder"
    # With the downgrade guard on, a zks1 to an RSA holder whose readers all read zk-v3 is refused.
    settings.CRYPTO_REFUSE_DOWNGRADE = True
    with pytest.raises(ZkError) as e:
        accounts.reseal(world.agent, "github-token", value_zk=zks1, expect=work["expect"], runner=world.runner)
    assert e.value.code == "crypto_downgrade_refused"
    settings.CRYPTO_REFUSE_DOWNGRADE = False
    assert sorted(accounts.reseal(world.agent, "github-token", value_zk=zks1, expect=work["expect"],
                                  runner=world.runner)) == ["box", "cloud-2"]


def test_a_reseal_that_drops_a_machine_holding_it_under_its_kid_is_refused(world):
    _cli(world.runner, "0.2.988")
    dk = _machine_rsa(world)
    new, _ = add_machine(world, "cloud-2")
    _cli(new.runner, "0.2.988")
    # Sealed to both machines: `box` by its RSA kid.
    value, _ = accounts.seal(world.agent, "github-token", "ghp_token", world.user)
    AgentCredential.objects.create(agent=world.agent, name="github-token", value_zk=value, kv=0,
                                   account=VaultEntryAccount.DELEGATED, delegated_by=world.user, provider="github")
    assert KID in _entries(value)
    only_new = zk_seal.seal_to("ghp_token", agent_id=str(world.agent.pk), name="github-token", kv=0,
                               recipients=[("device", new.ecdh_jkt, new.ecdh_public_jwk)])
    with pytest.raises(ZkError) as e:
        accounts.reseal(world.agent, "github-token", value_zk=only_new, expect=vault_engine.value_digest(value),
                        runner=new.runner)
    assert e.value.code == "zk_rewrap_required"
    assert dk.rsa_ready


# ── sealed AWS keys and sessions: sealed in a browser, checked here ─────────────────────


def _aws_v3(w, binding: str, name: str, recipients) -> str:
    return zk_seal.seal_to_v3('{"AccessKeyId":"AKIA"}', agent_id=binding, name=name, kv=0, recipients=recipients)


def test_a_session_sealed_to_a_machines_rsa_kid_is_for_its_machines(world, settings):
    _cli(world.runner, "0.2.988")
    dk = _machine_rsa(world)
    value = _aws_v3(world, "aws-grant:1", aws_sealed.SESSION_NAME,
                    [("device", KID, RSA_DEVICE_JWK, "rsa-oaep-4096")])
    aws_sealed.check_devices(value, world.agent, aws_sealed.SESSION_NAME)
    assert _open_rsa_device(value, "aws-grant:1", aws_sealed.SESSION_NAME) == '{"AccessKeyId":"AKIA"}'
    stranger = _aws_v3(world, "aws-grant:1", aws_sealed.SESSION_NAME,
                       [("device", I["rsa_user_kid"], RSA_USER_JWK, "rsa-oaep-4096")])
    with pytest.raises(aws_sealed.SealedError):
        aws_sealed.check_devices(stranger, world.agent, aws_sealed.SESSION_NAME)
    # The downgrade guard: P-256 to a machine with an approved RSA key, every reader on zk-v3.
    settings.CRYPTO_REFUSE_DOWNGRADE = True
    p256 = zk_seal.seal_to("x", agent_id="aws-grant:1", name=aws_sealed.SESSION_NAME, kv=0,
                           recipients=[("device", dk.ecdh_jkt, dk.ecdh_public_jwk)])
    with pytest.raises(aws_sealed.SealedError, match="RSA-4096"):
        aws_sealed.check_devices(p256, world.agent, aws_sealed.SESSION_NAME)
    _cli(world.runner, "0.2.900")
    aws_sealed.check_devices(p256, world.agent, aws_sealed.SESSION_NAME)  # its CLI cannot read zks3: allowed


def test_the_approvers_key_takes_an_rsa_entry_and_holders_carry_their_rsa_key(world, settings):
    _person_rsa(world)
    world.user.is_superuser = True
    world.user.save()
    (holder,) = aws_sealed.holder_candidates()
    assert holder["rsa_kid"] == I["rsa_user_kid"] and holder["rsa_binding"]["sig_alg"] == "es256"
    assert holder["kem_algs"][0] == "rsa-oaep-4096"
    res = world.client.get("/api/aws/sealed-keys/holders")
    assert res.status_code == 200 and res.json()[0]["rsa_kid"] == I["rsa_user_kid"]
    value = _aws_v3(world, "aws-role:labs", aws_sealed.KEY_NAME,
                    [("member", str(world.user.pk), RSA_USER_JWK, "rsa-oaep-4096")])
    assert aws_sealed.check_holders(value) == {world.user.pk}
    ks = UserVaultKeyset.objects.get(user=world.user)
    p256 = _aws_v3(world, "aws-role:labs", aws_sealed.KEY_NAME,
                   [("member", str(world.user.pk), ks.public_jwk, "ecdh-es")])
    assert aws_sealed.check_holders(p256) == {world.user.pk}  # guard off
    settings.CRYPTO_REFUSE_DOWNGRADE = True
    with pytest.raises(aws_sealed.SealedError, match="RSA-4096"):
        aws_sealed.check_holders(p256)


# ── chat secrets: sealed in the sharer's browser to the chat's machine ──────────────────


def _chat(w) -> Session:
    s = Session.objects.create(workspace=w.ws, created_by=w.user, origin=Session.ORIGIN_WEB, agent=w.agent)
    RunnerBinding.objects.create(session=s, runner=w.runner, session_key="task-a", emdash_project="eva",
                                 transcript_id="eb742bd8-0000-0000-0000-00000000000a")
    return s


def test_a_chats_recipients_carry_the_rsa_key_policy_and_cli(world):
    _cli(world.runner, "0.2.988")
    _machine_rsa(world)
    s = _chat(world)
    res = world.client.get(f"/api/canopy-sessions/{s.pk}/secrets/recipients")
    assert res.status_code == 200, res.content
    (r,) = res.json()["recipients"]
    assert r["target"] == world.device.ecdh_jkt and r["rsa_kid"] == KID and r["rsa_public_jwk"]["kty"] == "RSA"
    assert r["kem_algs"][0] == "rsa-oaep-4096" and r["reads_v3"] is True


def test_a_chat_secret_sealed_to_the_machines_rsa_kid_is_kept_and_opens(world, settings):
    _cli(world.runner, "0.2.988")
    dk = _machine_rsa(world)
    s = _chat(world)
    binding = chat_secrets.binding_id(s)
    value = zk_seal.seal_to_v3("ghp_x", agent_id=binding, name="GH_TOKEN", kv=0,
                               recipients=[("device", KID, RSA_DEVICE_JWK, "rsa-oaep-4096")])
    res = world.client.post(f"/api/canopy-sessions/{s.pk}/secrets", data={"name": "GH_TOKEN", "value_zk": value},
                            content_type="application/json")
    assert res.status_code == 201, res.content
    assert _open_rsa_device(SessionSecret.objects.get(session=s).value_zk, binding, "GH_TOKEN") == "ghp_x"
    stranger = zk_seal.seal_to_v3("ghp_x", agent_id=binding, name="GH_TOKEN", kv=0,
                                  recipients=[("device", I["rsa_user_kid"], RSA_USER_JWK, "rsa-oaep-4096")])
    with pytest.raises(chat_secrets.ShareRefusedError) as e:
        chat_secrets.set_secret(s, "GH_TOKEN", stranger)
    assert e.value.code == "stale_recipients"
    settings.CRYPTO_REFUSE_DOWNGRADE = True
    p256 = zk_seal.seal_to("ghp_x", agent_id=binding, name="GH_TOKEN", kv=0,
                           recipients=[("device", dk.ecdh_jkt, dk.ecdh_public_jwk)])
    with pytest.raises(chat_secrets.ShareRefusedError) as e:
        chat_secrets.set_secret(s, "GH_TOKEN", p256)
    assert e.value.code == "crypto_downgrade_refused"
    _cli(world.runner, "0.2.900")
    assert chat_secrets.set_secret(s, "GH_TOKEN", p256).value_zk == p256  # its CLI cannot read zks3


# ── coverage ───────────────────────────────────────────────────────────────────────────


def test_coverage_counts_aws_sessions_and_delegated_credentials_by_alg(world):
    _cli(world.runner, "0.2.988")
    _machine_rsa(world)
    _delegate(world)
    grant = AgentAwsRoleRequest.objects.create(
        agent=world.agent, role="labs", reason="r", requested_by=world.user, status=AgentAwsRoleRequest.APPROVED,
        delivery=AgentAwsRoleRequest.SEALED,
        sealed_session=_aws_v3(world, "aws-grant:1", aws_sealed.SESSION_NAME,
                               [("device", KID, RSA_DEVICE_JWK, "rsa-oaep-4096")]))
    assert grant.sealed_session
    AwsSealedKey.objects.create(role="labs", access_key_id="AKIAEXAMPLEEXAMPLE12",
                                value_zk=zk_seal.seal_to("k", agent_id="aws-role:labs", name="AWS_ACCESS_KEY", kv=0,
                                                         recipients=[("member", str(world.user.pk),
                                                                      v3.ec_jwk(ec.generate_private_key(
                                                                          ec.SECP256R1()).public_key()))]))
    report = crypto_coverage.report()
    assert report["sealed_elsewhere"]["aws_sessions"]["by_alg"] == {"rsa-oaep-4096": 1}
    assert report["sealed_elsewhere"]["aws_sealed_keys"]["by_alg"] == {"ecdh-es": 1}
    (vault,) = [v for v in report["vaults"].values() if v["sealed"]["by_alg"]]
    # The delegated credential, under its vault: RSA to the machine, P-256 to its person (no RSA key yet).
    assert vault["sealed"]["by_alg"] == {"rsa-oaep-4096": 1, "ecdh-es": 1}
