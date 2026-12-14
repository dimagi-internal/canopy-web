"""Connections v3 written and read through canopy-web (docs/vault/connections-v3/): the owner's v3
share (`sharing.share`), who a v3 connection is sealed to (`recipients.recipients_v3`), what a
machine reads (`tokens.material`) and writes back (`tokens.check_write`), the keeper, and the rule
that with canopy-web's RSA keys unset nothing changes for a v1 connection.

The RSA keys are the vectors' (tests/fixtures/connections_v3.py): one machine, eva-cloud, holds
the machine RSA key; every other machine keeps its P-256 key.
"""
from __future__ import annotations

import json

import pytest
from cryptography.hazmat.primitives import hashes
from django.utils import timezone

from apps.agents.credentials import vault_engine, zk, zk_seal
from apps.agents.models import AgentVaultEndorsement
from apps.common import crypto_registry as reg
from apps.connections import keeper, server_key, server_key_rsa, server_tokens, sharing, tokens, wire_v3
from apps.connections import recipients as rcpt
from apps.connections.models import Connection
from apps.connections.wire import WireError
from apps.harness import canopy_release, device_keys
from apps.harness.models import RunnerDeviceKey
from apps.passkeys.models import UserVaultKeyset
from tests.fixtures.connection_calls import TokensWorld, lease, machine_write, material_for, runner_call
from tests.fixtures.connection_calls import write_back as route_write_back
from tests.fixtures.connections import _refresh_plain, refused
from tests.fixtures.connections_v3 import (
    CW,
    CW_SIGNER,
    JWK,
    KID,
    MACHINE,
    OWNER,
    PSS,
    FakeKms,
    access_plain,
    endorse_v3,
    give_machine_rsa,
    give_owner_rsa,
    machine_sig,
    machine_write_v3,
    member_sig,
    open_as_owner,
    p1363,
    seal_v3,
    v3_share,
    v3_statement,
)
from tests.fixtures.vault_zk import conn_ref

pytestmark = pytest.mark.django_db

CANOPY_WEB = (KID["canopy_web"], KID["canopy_web_signer"])


@pytest.fixture(autouse=True)
def _no_rsa_keys():
    server_key_rsa.use_software_keys_for_tests(None, None)
    server_tokens._forget_all()
    yield
    server_key_rsa.use_software_keys_for_tests(None, None)
    server_tokens._forget_all()


@pytest.fixture
def rsa_keys():
    """canopy-web's two RSA keys, set up (the vectors' as software keys)."""
    server_key_rsa.use_software_keys_for_tests(recipient=CW, signer=CW_SIGNER)


@pytest.fixture
def world():
    """TokensWorld, where jj has the owner RSA key, eva-cloud holds the machine RSA key (approved, a
    CLI that reads v3, endorsed v3 by jj), and `conn` is eva's connection as connect left it."""
    w = TokensWorld()
    give_owner_rsa(w.person, w.person_priv)
    give_machine_rsa(w.eva_box)
    endorse_v3(w.eva, w.eva_box, w.person, w.person_priv)
    w.conn = w.evas()
    return w


def share_v3(world, conn=None, **kw) -> Connection:
    conn = conn or world.conn
    return sharing.share(conn, user=world.person, **v3_share(conn, world.person, **kw))


@pytest.fixture
def shared(world):
    """eva's connection shared as v3 to eva: sealed to jj's RSA key and eva-cloud's."""
    world.conn = share_v3(world, agents=[world.eva])
    return world


# ── the CLI that reads v3 ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("health, reads", [
    (None, False), ({}, False), ({"canopy_version": "0.2.997"}, False), ({"canopy_version": "0.2.998"}, True),
    ({"canopy_version": "0.3.0"}, True), ({"canopy_version": "junk"}, False),
])
def test_reads_connections_v3_from_a_boxs_reported_cli(health, reads):
    assert canopy_release.CONNECTIONS_V3_MIN_CLI == "0.2.998"
    assert canopy_release.reads_connections_v3(health) is reads


@pytest.mark.parametrize("rsa_ready, rsa_store, ecdh_store, signs", [
    (True, "software", "", True), (True, "dpapi", "", True), (True, "secure-enclave-sealed", "secure-enclave", True),
    (True, "tpm-sealed", "tpm", True), (True, "aws-kms", "aws-kms", False), (True, "kms-broker", "kms-broker", False),
    (True, "", "software", False),
    (False, "", "software", True), (False, "", "secure-enclave", False), (False, "", "aws-kms", False),
    (False, "", "", False),
])
def test_signs_v3_only_where_the_writers_key_can_sign(world, rsa_ready, rsa_store, ecdh_store, signs):
    key = world.eva_box
    key.rsa_store, key.ecdh_store = rsa_store, ecdh_store
    if not rsa_ready:
        key.rsa_approved_at = None
    assert sharing.signs_v3(key) is signs
    assert sharing.takes_v3(key) is signs  # the fixture's box runs a CLI that reads v3
    key.runner.health = {"canopy_version": "0.2.997"}
    assert sharing.takes_v3(key) is False


def test_share_state_does_not_offer_v3_to_a_box_whose_keys_are_in_kms(world):
    RunnerDeviceKey.objects.filter(pk=world.eva_box.pk).update(rsa_store="aws-kms", ecdh_store="aws-kms")
    state = sharing.share_state(world.conn, world.person)
    [box] = [c for c in state["candidates"] if c["runner_name"] == "eva-cloud"]
    assert box["rsa_kid"] == KID["machine"] and box["reads_connections_v3"] is False


# ── who a v3 connection is sealed to ───────────────────────────────────────────────


def test_is_v3_needs_a_v3_statement_and_a_zks3_envelope(shared):
    conn = shared.conn
    assert rcpt.is_v3(conn)
    assert sharing.statement_v(conn) == 3
    # A reconnect keeps the v3 statement beside a zks1 first seal: v1 until shared again.
    conn.sealed = "zks1:x"
    assert not rcpt.is_v3(conn)
    assert rcpt.is_v3(conn, conn.statement)  # the statement about to be in force decides
    assert not rcpt.is_v3(conn, {**conn.statement, "v": 1})


def test_v3_key_is_the_approved_rsa_key_else_the_p256_one(world):
    k = world.eva_box
    assert rcpt.v3_key(k) == (KID["machine"], JWK["machine"], reg.RSA_OAEP_4096)
    other = world.eva_box2
    assert rcpt.v3_key(other) == (other.ecdh_jkt, other.ecdh_public_jwk, reg.ECDH_ES)
    RunnerDeviceKey.objects.filter(pk=k.pk).update(rsa_approved_at=None)
    k.refresh_from_db()
    assert rcpt.v3_key(k) == (k.ecdh_jkt, k.ecdh_public_jwk, reg.ECDH_ES)  # not approved yet


def test_recipients_v3_are_the_owners_rsa_key_and_the_v3_vouched_machines(shared):
    conn = shared.conn
    assert rcpt.recipients_v3(conn) == [
        ("member", str(shared.person.pk), JWK["owner"], reg.RSA_OAEP_4096),
        ("device", KID["machine"], JWK["machine"], reg.RSA_OAEP_4096)]
    # recipients() dispatches, naming each by its v3 target.
    assert rcpt.recipients(conn) == [r[:3] for r in rcpt.recipients_v3(conn)]
    # eva's other machines are vouched for only by endorsements v1: a v3 statement reaches neither.
    assert {k.pk for k in rcpt.devices(conn)} == {shared.eva_box.pk}


def test_a_v3_endorsement_counts_only_by_someone_the_statement_trusts(world):
    AgentVaultEndorsement.objects.filter(agent=world.eva, key_alg=reg.RSA_OAEP_4096).delete()
    endorse_v3(world.eva, world.eva_box, world.ada, world.ada_priv)
    st = v3_statement(world.conn, agents=[world.eva])
    assert rcpt.device_reasons(world.conn, st) == []
    ada_jkt = device_keys.thumbprint(UserVaultKeyset.objects.get(user=world.ada).public_jwk)
    st = v3_statement(world.conn, agents=[world.eva], endorsers=[ada_jkt])
    assert [(k.pk, a.pk) for k, a in rcpt.device_reasons(world.conn, st)] == [(world.eva_box.pk, world.eva.pk)]


def test_a_forged_v3_endorsement_vouches_for_nothing(world):
    AgentVaultEndorsement.objects.filter(agent=world.eva, key_alg=reg.RSA_OAEP_4096).update(
        sig=reg.b64u(b"\x00" * 64))
    st = v3_statement(world.conn, agents=[world.eva])
    assert rcpt.device_reasons(world.conn, st) == []


def test_my_computers_under_v3_name_each_machine_by_its_v3_key(world):
    conn = world.persons()
    computer = world.computer
    # No RSA key: its ECDH thumbprint, under ecdh-es.
    assert [k.pk for k in rcpt.my_machines(world.person, [computer.ecdh_jkt], v3=True)] == [computer.pk]
    st = v3_statement(conn, my_computers=[computer.ecdh_jkt])
    assert [r[1:] for r in rcpt.recipients_v3(conn, st) if r[0] == "device"] == [
        (computer.ecdh_jkt, computer.ecdh_public_jwk, reg.ECDH_ES)]
    # Once it has an approved RSA key, only its RSA kid names it.
    RunnerDeviceKey.objects.filter(pk=world.eva_box.pk).update(rsa_kid="", rsa_public_jwk={}, rsa_approved_at=None)
    give_machine_rsa(computer)
    assert rcpt.my_machines(world.person, [computer.ecdh_jkt], v3=True) == []
    assert [k.pk for k in rcpt.my_machines(world.person, [KID["machine"]], v3=True)] == [computer.pk]
    # A v1 statement still names it by its ECDH thumbprint only.
    assert [k.pk for k in rcpt.my_machines(world.person, [computer.ecdh_jkt])] == [computer.pk]
    assert rcpt.my_machines(world.person, [KID["machine"]]) == []


def test_canopy_web_is_a_v3_recipient_only_when_the_statement_names_both_its_keys(world, rsa_keys):
    conn = world.conn
    conn.server_use = True
    cw = ("device", KID["canopy_web"], JWK["canopy_web"], reg.RSA_OAEP_4096)
    st = v3_statement(conn, agents=[world.eva], canopy_web=CANOPY_WEB)
    assert rcpt.server_recipient_v3(conn, st) == cw
    assert rcpt.recipients_v3(conn, st)[-1] == cw
    assert rcpt.server_recipient(conn, st) == cw[:3]
    for named in ((KID["canopy_web"], KID["machine"]), (KID["machine"], KID["canopy_web_signer"]),
                  (KID["canopy_web_signer"], KID["canopy_web"])):
        assert rcpt.server_recipient_v3(conn, {**st, "canopy_web": named[0], "canopy_web_signer": named[1]}) is None
    conn.server_use = False
    assert rcpt.server_recipient_v3(conn, st) is None
    conn.server_use = True
    server_key_rsa.use_software_keys_for_tests(None, None)
    assert rcpt.server_recipient_v3(conn, st) is None
    assert rcpt.server_kids() == ("", "")


def test_holders_waiting_revokers_and_prune_name_a_machine_by_its_rsa_kid(world):
    world.conn = share_v3(world, agents=[world.eva], to=[])  # sealed to jj alone: eva-cloud waits
    conn = world.conn
    assert rcpt.holders(conn) == []
    assert rcpt.waiting(conn) == [{"agent": "eva", "runner": "eva-cloud", "target": KID["machine"]}]
    world.conn = share_v3(world, agents=[world.eva])
    conn = world.conn
    assert [k.pk for k in rcpt.holders(conn)] == [world.eva_box.pk]
    assert rcpt.waiting(conn) == []
    assert rcpt.revokers(conn) == [KID["machine"]]


def test_prune_drops_a_machine_named_by_its_rsa_kid_and_names_its_runner(world):
    RunnerDeviceKey.objects.filter(pk=world.eva_box.pk).update(rsa_kid="", rsa_public_jwk={}, rsa_approved_at=None)
    computer = give_machine_rsa(world.computer)
    conn = share_v3(world, world.persons(), my_computers=[KID["machine"]])
    assert ("device", KID["machine"]) in zk_seal.sealed_targets(conn.sealed)
    RunnerDeviceKey.objects.filter(pk=computer.pk).update(status=RunnerDeviceKey.REVOKED)
    conn.refresh_from_db()
    assert rcpt.prune(conn) == ["jj-computer"]
    conn.refresh_from_db()
    assert zk_seal.sealed_targets(conn.sealed) == {("member", str(world.person.pk))}
    assert conn.sealed.startswith(zk_seal.SEALED_V3_PREFIX) and rcpt.is_v3(conn)


def test_endorsements_of_device_v3_find_the_v3_rows_of_a_kid(world):
    rows = rcpt.endorsements_of_device_v3([world.eva.pk], KID["machine"])
    assert [(r["agent_id"], r["target"], r["key_alg"], r["sig_alg"]) for r in rows] == [
        (str(world.eva.pk), KID["machine"], reg.RSA_OAEP_4096, reg.ES256)]
    assert rcpt.endorsements_of_device_v3([world.eva.pk], world.eva_box.ecdh_jkt) == []


def test_owner_rsa_is_the_bound_rsa_key_of_the_owner_key(world):
    got = rcpt.owner_rsa(world.conn)
    assert got["kid"] == KID["owner"] and got["public_jwk"] == JWK["owner"] and got["binding"]["sig_alg"] == reg.ES256
    ks = UserVaultKeyset.objects.get(user=world.person)
    assert reg.verify(reg.ES256, zk.rsa_binding_msg(world.person.pk, world.conn.owner_key, KID["owner"]).encode(),
                      got["binding"]["sig"], ks.public_jwk)
    UserVaultKeyset.objects.filter(user=world.person).update(rsa_kid="")
    assert rcpt.owner_rsa(world.conn) is None
# ── the owner's v3 share ───────────────────────────────────────────────────────────


def test_a_v3_share_is_stored_with_its_rsa_statement_signature(shared):
    conn = Connection.objects.get(pk=shared.conn.pk)
    assert conn.state == Connection.ACTIVE and conn.statement["v"] == 3 and conn.statement_version == 1
    assert len(conn.statement_sig) == 683  # RSA-PSS-4096, base64url: wider than a v1 column held
    assert wire_v3.verify_statement(conn.statement, conn.statement_sig, JWK["owner"])
    assert zk_seal.sealed_targets(conn.sealed) == {("member", str(shared.person.pk)), ("device", KID["machine"])}
    assert {(e["target"], e["alg"]) for e in wire_v3.sealed_entries(conn.sealed)} == {
        (str(shared.person.pk), reg.RSA_OAEP_4096), (KID["machine"], reg.RSA_OAEP_4096)}
    assert open_as_owner(conn, conn.sealed, "refresh")["statement_floor"] == 1
    assert conn.sealed_sig["by"] == {"kind": "member", "target": str(shared.person.pk), "public_jwk": JWK["owner"]}
    assert sharing.statement_v(conn) == 3


def test_a_683_character_statement_sig_round_trips(world):
    Connection.objects.filter(pk=world.conn.pk).update(statement_sig="A" * 683)
    assert Connection.objects.get(pk=world.conn.pk).statement_sig == "A" * 683
    assert Connection._meta.get_field("statement_sig").max_length == 1024


def test_v1_then_v3_is_allowed_and_v3_never_goes_back_to_v1(world):
    world.conn = world.shared(world.conn, agents=[world.eva])
    assert sharing.statement_v(world.conn) == 1
    world.conn = share_v3(world, agents=[world.eva])
    assert sharing.statement_v(world.conn) == 3 and world.conn.statement_version == 2
    from tests.fixtures.connections import browser_share  # noqa: PLC0415 — the v1 share, once

    e = refused(world.conn, world.person, "statement_downgrade",
                **browser_share(world.conn, world.person, world.person_priv, agents=[world.eva]))
    assert e.status == 409
    assert Connection.objects.get(pk=world.conn.pk).statement["v"] == 3


def test_a_v3_statement_must_move_the_version_forward(shared):
    refused(shared.conn, shared.person, "statement_stale",
            **v3_share(shared.conn, shared.person, agents=[shared.eva], version=shared.conn.statement_version))


def test_a_v3_share_from_an_owner_with_no_rsa_key_is_refused(world):
    UserVaultKeyset.objects.filter(user=world.person).update(rsa_kid="", rsa_public_jwk={}, rsa_binding={})
    kw = v3_share(world.conn, world.person, agents=[world.eva], to=[])
    e = refused(world.conn, world.person, "no_rsa_key", **kw)
    assert e.status == 422


def test_a_v3_statement_signed_by_another_key_is_refused(world):
    refused(world.conn, world.person, "bad_signature",
            **v3_share(world.conn, world.person, agents=[world.eva], sign_with=MACHINE))


def _swap_sealed(conn, kw, rs, *, expect=None, sig=None):
    value = seal_v3(conn, "refresh", _refresh_plain(conn, statement_floor=kw["statement"]["version"]), rs)
    return {**kw, "sealed": value,
            "sealed_sig": sig or member_sig(conn, value, "refresh", conn.sealed_digest if expect is None else expect)}


def _owner_rsa(world):
    return ("member", str(world.person.pk), JWK["owner"], reg.RSA_OAEP_4096)


def _machine_rsa():
    return ("device", KID["machine"], JWK["machine"], reg.RSA_OAEP_4096)


def test_a_v3_envelope_to_a_stranger_is_refused(world):
    kw = v3_share(world.conn, world.person, agents=[world.eva])
    stranger = ("device", world.echo_box.ecdh_jkt, world.echo_box.ecdh_public_jwk, reg.ECDH_ES)
    refused(world.conn, world.person, "foreign_reader",
            **_swap_sealed(world.conn, kw, [_owner_rsa(world), _machine_rsa(), stranger]))


def test_a_v3_envelope_must_include_the_owner(world):
    kw = v3_share(world.conn, world.person, agents=[world.eva])
    refused(world.conn, world.person, "foreign_reader", **_swap_sealed(world.conn, kw, [_machine_rsa()]))


@pytest.mark.parametrize("which", ["owner_ecdh", "machine_ecdh", "machine_other_rsa_key"])
def test_each_v3_entry_must_be_by_its_recipients_alg_and_key(world, which):
    kw = v3_share(world.conn, world.person, agents=[world.eva])
    ks = UserVaultKeyset.objects.get(user=world.person)
    owner, machine = _owner_rsa(world), _machine_rsa()
    if which == "owner_ecdh":  # the owner has an RSA key: a P-256 entry to them is a downgrade
        owner = ("member", str(world.person.pk), ks.public_jwk, reg.ECDH_ES)
    elif which == "machine_ecdh":
        machine = ("device", KID["machine"], world.eva_box.ecdh_public_jwk, reg.ECDH_ES)
    else:
        machine = ("device", KID["machine"], JWK["owner"], reg.RSA_OAEP_4096)
    e = refused(world.conn, world.person, "zk_wrong_key_alg", **_swap_sealed(world.conn, kw, [owner, machine]))
    assert e.status == 422


def test_a_v3_statement_takes_only_zks3_envelopes(world):
    kw = v3_share(world.conn, world.person, agents=[world.eva])
    refused(world.conn, world.person, "zk_bad_shape", **{**kw, "sealed": "zks1:" + kw["sealed"][5:]})


@pytest.mark.parametrize("change", ["v1_macs", "by_a_machine", "wrong_expect", "not_over_this_value"])
def test_a_v3_envelope_needs_the_owners_v3_writer_signature(world, change):
    conn = world.conn
    kw = v3_share(conn, world.person, agents=[world.eva])
    if change == "v1_macs":
        sig = {"by": {}, "expect": conn.sealed_digest, "macs": []}
    elif change == "by_a_machine":
        sig = wire_v3.writer_sig(kw["sealed"], binding=conn.binding, name="refresh", expect=conn.sealed_digest,
                                 by_kind="member", by_target=str(world.person.pk), public_jwk=JWK["machine"],
                                 sign=lambda m: MACHINE.sign(m, PSS, hashes.SHA256()))
    elif change == "wrong_expect":
        sig = member_sig(conn, kw["sealed"], "refresh", "0" * 64)
    else:
        other = seal_v3(conn, "refresh", _refresh_plain(conn, statement_floor=1), [_owner_rsa(world), _machine_rsa()])
        sig = member_sig(conn, other, "refresh", conn.sealed_digest)
        sig = {**sig, "entries": [e for e in wire_v3.check_writer_sig(kw["sealed"], kw["sealed_sig"])["entries"]]}
    refused(world.conn, world.person, "bad_writer_sig", **{**kw, "sealed_sig": sig})


def test_a_v3_share_can_carry_its_access_envelope(world):
    conn = share_v3(world, agents=[world.eva], access=True)
    assert conn.access_sealed.startswith(zk_seal.SEALED_V3_PREFIX)
    assert open_as_owner(conn, conn.access_sealed, "access")["access_token"] == "00D!v3-fresh"


def test_a_v3_share_drops_a_stale_v1_access_envelope_it_did_not_reseal(world):
    world.conn = world.shared(world.conn, agents=[world.eva])
    lease_id = lease(world, world.box_a).json()["lease_id"]
    assert route_write_back(world, world.box_a, machine_write(world, world.conn, world.box_a, lease_id)).status_code \
        == 200
    world.conn.refresh_from_db()
    assert world.conn.access_sealed.startswith("zks1:")
    conn = share_v3(world, agents=[world.eva])
    conn.refresh_from_db()
    assert (conn.access_sealed, conn.access_sig, conn.access_expires_at) == ("", None, None)


# ── a v3 share naming canopy-web ───────────────────────────────────────────────────


def test_a_v3_share_names_canopy_web_by_both_its_kids(world, rsa_keys):
    conn = share_v3(world, agents=[world.eva], canopy_web=CANOPY_WEB)
    assert conn.server_use
    assert ("device", KID["canopy_web"]) in zk_seal.sealed_targets(conn.sealed)
    assert rcpt.server_reachable(conn) is True
    assert not rcpt.unconfirmed_server_target(conn)


@pytest.mark.parametrize("named", [(KID["canopy_web"], KID["machine"]), (KID["machine"], KID["canopy_web_signer"])])
def test_a_v3_share_naming_other_keys_for_canopy_web_is_refused(world, rsa_keys, named):
    st = v3_statement(world.conn, agents=[world.eva], canopy_web=named)
    kw = v3_share(world.conn, world.person, statement=st, to=[_machine_rsa()])
    refused(world.conn, world.person, "bad_canopy_web", **kw)


def test_with_the_rsa_keys_unset_a_v3_statement_cannot_name_canopy_web(world):
    st = v3_statement(world.conn, agents=[world.eva], canopy_web=CANOPY_WEB)
    kw = v3_share(world.conn, world.person, statement=st, to=[_machine_rsa()])
    e = refused(world.conn, world.person, "bad_canopy_web", **kw)
    assert e.status == 422


def test_a_v3_share_naming_canopy_web_while_its_keys_cannot_be_read_says_try_again(world, settings, monkeypatch):
    settings.CONNECTIONS_SERVER_RSA_KMS_KEY = "alias/r"
    settings.CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY = "alias/s"
    monkeypatch.setattr(server_key, "_client", lambda: FakeKms(fail=True))
    server_key_rsa._reset()
    try:
        st = v3_statement(world.conn, agents=[world.eva], canopy_web=CANOPY_WEB)
        kw = v3_share(world.conn, world.person, statement=st, to=[_machine_rsa()])
        e = refused(world.conn, world.person, "try_again", **kw)
        assert e.status == 503
    finally:
        server_key_rsa._reset()


def test_a_limited_lend_cannot_name_canopy_web_in_v3(world, rsa_keys):
    Connection.objects.filter(pk=world.conn.pk).update(owner_turns_only=True)
    world.conn.refresh_from_db()
    st = v3_statement(world.conn, agents=[world.eva], canopy_web=CANOPY_WEB)
    refused(world.conn, world.person, "bad_canopy_web",
            **v3_share(world.conn, world.person, statement=st, to=[_machine_rsa()]))


# ── what the owner's browser is told ───────────────────────────────────────────────


def test_share_state_offers_each_machines_rsa_key_and_the_owners(world):
    state = sharing.share_state(world.conn, world.person)
    by_runner = {c["runner_name"]: c for c in state["candidates"] if c["kind"] == "device"}
    rsa, plain = by_runner["eva-cloud"], by_runner["eva-cloud-2"]
    assert (rsa["rsa_kid"], rsa["rsa_public_jwk"]) == (KID["machine"], JWK["machine"])
    assert rsa["reads_connections_v3"] is True
    assert (plain["rsa_kid"], plain["rsa_public_jwk"], plain["reads_connections_v3"]) == ("", None, False)
    assert reg.RSA_OAEP_4096 in rsa["kem_algs"] and rsa["kem_algs"]
    [me] = [c for c in state["candidates"] if c["kind"] == "member"]
    assert me["reads_connections_v3"] is True and me["kem_algs"]
    assert state["owner_rsa"]["kid"] == KID["owner"] and state["owner_rsa"]["public_jwk"] == JWK["owner"]
    assert state["statement_v"] == 0 and state["connections_v3_min_cli"] == canopy_release.CONNECTIONS_V3_MIN_CLI
    # The endorsement v3 of eva-cloud's RSA key comes with it, so the browser can trust that key.
    assert any(e.get("v") == 3 and e["target"] == KID["machine"] for e in state["endorsements"])
    assert state["server"]["rsa"] is None  # canopy-web's RSA keys are unset


def test_share_state_says_v3_once_shared_so(shared):
    state = sharing.share_state(shared.conn, shared.person)
    assert state["statement_v"] == 3


def _only_eva_cloud(world):
    """eva's other machines lose their endorsements: a v1 share then reaches eva-cloud alone."""
    AgentVaultEndorsement.objects.filter(agent=world.eva, key_alg="").exclude(target=world.eva_box.ecdh_jkt).delete()


def test_v3_ready_when_the_owner_and_every_machine_can_go_to_v3(world):
    _only_eva_cloud(world)
    conn = world.shared(world.conn, agents=[world.eva])
    assert [k.pk for k in rcpt.devices(conn)] == [world.eva_box.pk]
    assert sharing.v3_ready(conn)


@pytest.mark.parametrize("why", ["old_cli", "no_v3_endorsement", "no_rsa_key", "owner_no_rsa", "kms_rsa_key"])
def test_v3_ready_is_false_while_something_cannot_read_v3(world, why):
    _only_eva_cloud(world)
    conn = world.shared(world.conn, agents=[world.eva])
    if why == "old_cli":
        world.eva_box.runner.health = {"canopy_version": "0.2.997"}
        world.eva_box.runner.save(update_fields=["health"])
    elif why == "no_v3_endorsement":
        AgentVaultEndorsement.objects.filter(agent=world.eva, key_alg=reg.RSA_OAEP_4096).delete()
    elif why == "no_rsa_key":
        RunnerDeviceKey.objects.filter(pk=world.eva_box.pk).update(rsa_approved_at=None)
    elif why == "kms_rsa_key":  # a cloud box: it could read v3 but never sign a refresh
        RunnerDeviceKey.objects.filter(pk=world.eva_box.pk).update(rsa_store="aws-kms")
    else:
        UserVaultKeyset.objects.filter(user=world.person).update(rsa_kid="")
    assert not sharing.v3_ready(conn)


def test_v3_ready_is_false_for_a_v3_or_never_shared_connection(shared):
    assert not sharing.v3_ready(shared.conn)
    assert not sharing.v3_ready(shared.persons())


@pytest.fixture
def v1_key():
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415 — canopy-web's v1 key, here only

    server_key.use_software_key_for_tests(ec.generate_private_key(ec.SECP256R1()))
    yield
    server_key.use_software_key_for_tests(None)


def test_with_the_rsa_keys_unset_a_connection_canopy_web_uses_stays_v1(world, v1_key):
    _only_eva_cloud(world)
    Connection.objects.filter(pk=world.conn.pk).update(server_use=True)
    conn = world.shared(world.conn, agents=[world.eva], canopy_web=server_key.thumbprint())
    assert conn.server_use and sharing.statement_v(conn) == 1
    assert not sharing.v3_ready(conn)
    state = sharing.share_state(conn, world.person)
    assert state["server"]["rsa"] is None and state["server"]["available"] is True
    server_key_rsa.use_software_keys_for_tests(recipient=CW, signer=CW_SIGNER)
    assert sharing.v3_ready(conn)
    assert sharing.share_state(conn, world.person)["server"]["rsa"]["kid"] == KID["canopy_web"]


# ── what a machine reads ───────────────────────────────────────────────────────────

V1_MATERIAL_KEYS = {"id", "provider", "workspace", "binding", "account_id", "account_label", "sealed", "sealed_sig",
                    "sealed_digest", "access_sealed", "access_sig", "access_expires_at", "statement",
                    "statement_sig", "owner", "endorsements", "recipients", "app", "lease",
                    "rotates_refresh_token", "agent_id", "agent_slug"}


def test_a_v1_connections_material_is_what_it_always_was(world):
    conn = world.shared(world.conn, agents=[world.eva])
    r = material_for(world, world.box_a)
    assert r.status_code == 200, r.content
    body = r.json()
    assert set(body) == V1_MATERIAL_KEYS and b'"v3"' not in r.content
    assert {frozenset(x) for x in body["recipients"]} == {frozenset({"kind", "target", "public_jwk", "runner_name"})}
    assert {x["target"] for x in body["recipients"]} >= {str(world.person.pk), world.eva_box.ecdh_jkt}
    assert body["sealed"] == conn.sealed and body["statement"]["v"] == 1


def test_a_v1_connections_keeper_work_has_no_v3_member(world):
    conn = world.shared(world.conn, agents=[world.eva],
                        to=[("device", world.eva_box.ecdh_jkt, world.eva_box.ecdh_public_jwk)])
    r = runner_call(world, world.box_a, "GET", "/vault-keeper/connections")
    assert r.status_code == 200, r.content
    [work] = [c for c in r.json()["connections"] if c["id"] == str(conn.pk)]
    assert work["waiting"] and set(work) == V1_MATERIAL_KEYS | {"waiting", "revoking", "revoke_at_provider"}


def test_a_v3_connections_material_says_who_to_seal_to_and_by_which_alg(shared):
    r = material_for(shared, shared.box_a)
    assert r.status_code == 200, r.content
    body = r.json()
    assert set(body) == V1_MATERIAL_KEYS | {"v3"}
    owner = str(shared.person.pk)
    assert [(x["kind"], x["target"], x["runner_name"]) for x in body["recipients"]] == [
        ("member", owner, ""), ("device", KID["machine"], "eva-cloud")]
    assert all("alg" not in x for x in body["recipients"])
    v3 = body["v3"]
    assert v3["owner_rsa"]["kid"] == KID["owner"] and v3["owner_rsa"]["binding"]["sig_alg"] == reg.ES256
    assert [(x["target"], x["public_jwk"], x["alg"]) for x in v3["recipients"]] == [
        (owner, JWK["owner"], reg.RSA_OAEP_4096), (KID["machine"], JWK["machine"], reg.RSA_OAEP_4096)]
    assert v3["server"] is None
    assert v3["you"] == {"target": KID["machine"], "public_jwk": JWK["machine"], "alg": reg.RSA_OAEP_4096,
                         "sig_alg": reg.RSA_PSS_4096}
    assert any(e.get("v") == 3 and e["target"] == KID["machine"] for e in body["endorsements"])


def test_a_v3_connection_canopy_web_reads_lists_both_its_keys(world, rsa_keys):
    world.conn = share_v3(world, agents=[world.eva], canopy_web=CANOPY_WEB)
    body = material_for(world, world.box_a).json()
    assert body["v3"]["server"] == {"kid": KID["canopy_web"], "public_jwk": JWK["canopy_web"],
                                    "signer_kid": KID["canopy_web_signer"],
                                    "signer_public_jwk": JWK["canopy_web_signer"]}
    assert body["v3"]["recipients"][-1] == {"kind": "device", "target": KID["canopy_web"],
                                            "public_jwk": JWK["canopy_web"], "alg": reg.RSA_OAEP_4096,
                                            "runner_name": "canopy-web"}


def test_a_machine_with_no_rsa_key_is_named_by_its_p256_key_in_v3(world):
    computer = world.computer
    conn = share_v3(world, world.persons(), my_computers=[computer.ecdh_jkt])
    assert {(e["target"], e["alg"]) for e in wire_v3.sealed_entries(conn.sealed)} == {
        (str(world.person.pk), reg.RSA_OAEP_4096), (computer.ecdh_jkt, reg.ECDH_ES)}
    out = tokens.material(conn, computer)
    assert out["v3"]["you"] == {"target": computer.ecdh_jkt, "public_jwk": computer.ecdh_public_jwk,
                                "alg": reg.ECDH_ES, "sig_alg": reg.ES256}


# ── what a machine writes back ─────────────────────────────────────────────────────


def _lease(world, name=None):
    r = lease(world, name or world.box_a)
    assert r.status_code == 200, r.content
    return r.json()["lease_id"]


def _written(world, body, code=200):
    r = route_write_back(world, world.box_a, body)
    assert r.status_code == code, r.content
    return r.json()


def test_a_machine_writes_back_a_v3_access_envelope_signed_by_its_rsa_key(shared):
    conn = shared.conn
    _written(shared, machine_write_v3(conn, _lease(shared)))
    conn.refresh_from_db()
    assert conn.access_sealed.startswith(zk_seal.SEALED_V3_PREFIX)
    assert conn.access_sig["by"] == {"kind": "device", "target": KID["machine"], "public_jwk": JWK["machine"]}
    assert open_as_owner(conn, conn.access_sealed, "access")["access_token"] == "00D!v3-fresh"
    assert wire_v3.writer_verifies(conn.access_sealed, conn.access_sig, binding=conn.binding, name="access",
                                   kind="member", target=str(shared.person.pk))
    assert rcpt.writer_provable_v3(conn, conn.access_sig["by"])


def test_a_rotated_v3_write_back_reseals_the_refresh_envelope(shared):
    conn = shared.conn
    old = conn.sealed_digest
    _written(shared, machine_write_v3(conn, _lease(shared), rotated=True))
    conn.refresh_from_db()
    assert conn.sealed_digest != old and conn.sealed_sig["expect"] == old
    assert open_as_owner(conn, conn.sealed, "refresh") == {"refresh_token": "5Aep_rotated"}
    # The machine can still read what it wrote, and the owner's next material says so.
    assert rcpt.revokers(conn) == [KID["machine"]]


def test_a_v3_connection_refuses_a_zks1_write(shared):
    conn = shared.conn
    lease_id = _lease(shared)
    body = machine_write(shared, conn, shared.box_a, lease_id,
                         to=[rcpt.owner_member(conn), ("device", shared.eva_box.ecdh_jkt,
                                                       shared.eva_box.ecdh_public_jwk)])
    assert _written(shared, body, 422)["error"] == "wrong_format"


def test_a_v3_connection_refuses_writer_macs_on_a_zks3_value(shared):
    conn = shared.conn
    body = machine_write_v3(conn, _lease(shared), sig={"by": {"kind": "device", "target": KID["machine"],
                                                              "public_jwk": JWK["machine"]},
                                                       "expect": "", "macs": []})
    assert _written(shared, body, 422)["error"] == "wrong_format"


def test_a_v3_write_must_seal_each_recipient_by_its_alg(shared):
    conn = shared.conn
    ks = UserVaultKeyset.objects.get(user=shared.person)
    rs = [("member", str(shared.person.pk), ks.public_jwk, reg.ECDH_ES), _machine_rsa()]
    assert _written(shared, machine_write_v3(conn, _lease(shared), to=rs), 422)["error"] == "zk_wrong_key_alg"


def test_a_v3_write_to_a_stranger_is_refused(shared):
    rs = [*rcpt.recipients_v3(shared.conn),
          ("device", shared.echo_box.ecdh_jkt, shared.echo_box.ecdh_public_jwk, reg.ECDH_ES)]
    assert _written(shared, machine_write_v3(shared.conn, _lease(shared), to=rs), 422)["error"] == "foreign_reader"


def test_a_v3_write_must_keep_the_owner(shared):
    body = machine_write_v3(shared.conn, _lease(shared), to=[_machine_rsa()])
    assert _written(shared, body, 422)["error"] == "zk_rewrap_required"


@pytest.mark.parametrize("change", ["another_target", "another_key", "does_not_verify", "wrong_expect"])
def test_a_v3_write_is_signed_by_the_writing_machines_own_key(shared, change):
    conn = shared.conn
    lease_id = _lease(shared)
    conn.refresh_from_db()
    value = seal_v3(conn, "access", access_plain(conn, conn.statement_version), rcpt.recipients_v3(conn))
    expect = vault_engine.value_digest(conn.access_sealed)
    if change == "another_target":  # the owner's key, under its own kid: not this machine
        sig = machine_sig(conn, value, "access", expect, target=KID["owner"], jwk=JWK["owner"],
                          sign=lambda m: OWNER.sign(m, PSS, hashes.SHA256()))
    elif change == "another_key":  # this machine's name, someone else's key
        sig = machine_sig(conn, value, "access", expect, jwk=JWK["owner"],
                          sign=lambda m: OWNER.sign(m, PSS, hashes.SHA256()))
    elif change == "does_not_verify":
        sig = {**machine_sig(conn, value, "access", expect),
               "sig": machine_sig(conn, value, "access", "f" * 64)["sig"]}
    else:
        sig = machine_sig(conn, value, "access", "f" * 64)
    body = machine_write_v3(conn, lease_id, value=value, sig=sig)
    assert _written(shared, body, 422)["error"] == "bad_writer_sig"


def test_a_v3_writer_the_statement_no_longer_vouches_for_is_refused(shared):
    conn = Connection.objects.get(pk=shared.conn.pk)
    allowed, keep, v3_keys = tokens.write_rule(conn)
    value = seal_v3(conn, "access", access_plain(conn, conn.statement_version), rcpt.recipients_v3(conn))
    sig = machine_sig(conn, value, "access", "")
    tokens.check_write(value, sig, name="access", allowed=allowed, keep=keep, writer=shared.eva_box, expect="",
                       row=conn, v3_keys=v3_keys)  # accepted while vouched for
    AgentVaultEndorsement.objects.filter(agent=shared.eva, key_alg=reg.RSA_OAEP_4096).delete()
    with pytest.raises(WireError) as e:
        tokens.check_write(value, sig, name="access", allowed=allowed, keep=keep, writer=shared.eva_box, expect="",
                           row=conn, v3_keys=v3_keys)
    assert e.value.code == "bad_writer_sig" and "does not let" in e.value.detail


def test_a_v1_connection_refuses_a_zks3_write_or_a_v3_signature(world):
    conn = world.shared(world.conn, agents=[world.eva])
    lease_id = _lease(world)
    conn.refresh_from_db()
    rs = [(*r, reg.ECDH_ES) for r in rcpt.recipients(conn)]
    value = seal_v3(conn, "access", access_plain(conn, conn.statement_version), rs)
    sig = machine_sig(conn, value, "access", "", target=world.eva_box.ecdh_jkt, jwk=world.eva_box.ecdh_public_jwk,
                      sign=lambda m: p1363(world.eva_ecdh, m))
    assert _written(world, machine_write_v3(conn, lease_id, value=value, sig=sig), 422)["error"] == "wrong_format"
    body = machine_write(world, conn, world.box_a, lease_id)
    body["access_sig"] = sig
    assert _written(world, body, 422)["error"] == "wrong_format"
    assert _written(world, machine_write(world, conn, world.box_a, lease_id))  # v1 as before


def test_a_machine_with_no_rsa_key_writes_v3_with_its_p256_key(world):
    computer = world.computer
    ecdh = world.machines["jj-computer"][2]
    conn = share_v3(world, world.persons(), my_computers=[computer.ecdh_jkt])
    lease_id = tokens.take_lease(conn, computer)["lease_id"]
    conn.refresh_from_db()
    value = seal_v3(conn, "access", access_plain(conn, conn.statement_version), rcpt.recipients_v3(conn))
    by = {"target": computer.ecdh_jkt, "jwk": computer.ecdh_public_jwk, "sign": lambda m: p1363(ecdh, m)}
    sig = machine_sig(conn, value, "access", "", **by)
    assert sig["sig_alg"] == reg.ES256
    tokens.write_back(conn, device_key=computer, lease_id=lease_id, access_sealed=value, access_sig=sig,
                      access_expires_at=timezone.now() + timezone.timedelta(minutes=30), expect=conn.sealed_digest,
                      rotated=False)
    conn.refresh_from_db()
    assert conn.access_sig["by"]["target"] == computer.ecdh_jkt
    assert open_as_owner(conn, conn.access_sealed, "access")["access_token"] == "00D!v3-fresh"


# ── the keeper ─────────────────────────────────────────────────────────────────────


def test_the_keeper_finds_a_v3_connection_held_under_its_rsa_kid(shared):
    runner = shared.eva_box.runner
    assert keeper.work(runner) == []  # nobody waits
    Connection.objects.filter(pk=shared.conn.pk).update(state=Connection.REVOKING)
    [work] = keeper.work(runner)
    assert work["id"] == shared.conn.pk and work["revoking"] and work["v3"]["you"]["target"] == KID["machine"]
    keeper.confirm_revoked(shared.conn, runner, shared.eva_box, revoked=True)
    assert not Connection.objects.filter(pk=shared.conn.pk).exists()


def test_the_keeper_reseals_a_v3_connection_with_its_rsa_key(shared):
    conn = Connection.objects.get(pk=shared.conn.pk)
    rs = rcpt.recipients_v3(conn)
    sealed = seal_v3(conn, "refresh", json.dumps({"refresh_token": "same"}), rs)
    out = keeper.reseal(conn, shared.eva_box.runner, shared.eva_box, sealed=sealed,
                        sealed_sig=machine_sig(conn, sealed, "refresh", conn.sealed_digest), expect=conn.sealed_digest)
    assert out == ["eva-cloud"]
    conn.refresh_from_db()
    assert conn.sealed == sealed and conn.sealed_sig["by"]["target"] == KID["machine"]


def test_the_keeper_cannot_reseal_a_v3_connection_as_v1(shared):
    conn = Connection.objects.get(pk=shared.conn.pk)
    rs = [rcpt.owner_member(conn), ("device", shared.eva_box.ecdh_jkt, shared.eva_box.ecdh_public_jwk)]
    sealed = zk_seal.seal_to(json.dumps({"refresh_token": "same"}), agent_id=conn.binding, name="refresh", kv=0,
                             recipients=rs)
    sig = conn_ref.writer_sig(conn.binding, "refresh", conn.sealed_digest, sealed, shared.eva_ecdh, "device",
                              shared.eva_box.ecdh_jkt, {(k, t): zk.public_key(j) for k, t, j in rs})
    with pytest.raises(WireError) as e:
        keeper.reseal(conn, shared.eva_box.runner, shared.eva_box, sealed=sealed, sealed_sig=sig,
                      expect=conn.sealed_digest)
    # Its ECDH thumbprint is one of its names, so it is still a holder; the format is what is wrong.
    assert e.value.code == "wrong_format", e.value.detail


def test_a_waiting_rsa_machine_is_waited_on_by_its_kid(world):
    world.conn = share_v3(world, agents=[world.eva], to=[])
    assert [w["target"] for w in rcpt.waiting(world.conn)] == [KID["machine"]]
    r = material_for(world, world.box_a)
    assert r.status_code == 409 and r.json()["error"] == "waiting"
