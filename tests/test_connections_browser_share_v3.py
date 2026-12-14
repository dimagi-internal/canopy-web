"""What the owner's browser writes as connections v3, through what canopy-web checks.

`docs/vault/connections-v3/connections_v3_browser_share.json` is written by the browser's own
code (`frontend/src/vault/connectionShareV3.test.ts`, which also holds it to what that code
writes today): a first share after connect, from canopy-web's `zks1` first seal to the owner's
P-256 key, re-sealed as `zks3` to the owner's RSA key and canopy-web's RSA recipient key under a
v3 statement signed by the owner's RSA key. Here it goes through the real share route, and
canopy-web then opens it with its own key, as the vectors' software stand-in for KMS.

The owner's keys and ids are the fixture's (the vectors'), because the signed statement names
them. Nothing here generates an RSA key.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from django.contrib.auth import get_user_model
from django.test import Client

from apps.common import crypto_registry as reg
from apps.connections import server_key_rsa, server_tokens, sharing, wire_v3
from apps.connections.models import Connection
from apps.connections.wire import WireError
from apps.passkeys.models import UserVaultKeyset
from apps.passkeys.testing import grant_step_up
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.connections import sf_app
from tests.fixtures.vault_zk import conn_ref

pytestmark = pytest.mark.django_db

DIR = Path(__file__).resolve().parents[1] / "docs" / "vault" / "connections-v3"
FIXTURE = json.loads((DIR / "connections_v3_browser_share.json").read_text())
VECTORS = json.loads((DIR / "connections_v3_vectors.json").read_text())
KEYS = FIXTURE["keys"]
OWNER = FIXTURE["users"]["owner"]


def _rsa_priv(name: str):
    return serialization.load_der_private_key(reg.unb64u(VECTORS["keys"][name]["pkcs8_b64u"]), None)


@pytest.fixture(autouse=True)
def _canopy_web_keys(settings):
    """canopy-web's two RSA keys, the vectors' (as the browser was shown them), and statements naming it allowed."""
    settings.CONNECTIONS_SERVER_STATEMENTS = True
    server_key_rsa.use_software_keys_for_tests(recipient=_rsa_priv("canopy_web"), signer=_rsa_priv("canopy_web_signer"))
    server_tokens._forget_all()
    yield
    server_key_rsa.use_software_keys_for_tests(None, None)
    server_tokens._forget_all()


def _world() -> tuple[Connection, object]:
    """The connection as the fixture's `state` shows it, and its owner, whose keyset has the RSA key."""
    state = FIXTURE["state"]
    person = get_user_model().objects.create_user(id=int(OWNER), username="jj", email="jj@dimagi.com")
    UserVaultKeyset.objects.create(user=person, public_jwk=KEYS["owner_ec"]["public_jwk"], seals=[])
    UserVaultKeyset.objects.filter(user=person).update(
        rsa_public_jwk=KEYS["owner_rsa"]["public_jwk"], rsa_kid=KEYS["owner_rsa"]["kid"],
        rsa_binding=KEYS["owner_rsa"]["binding"])
    ws = Workspace.objects.create(slug="w", display_name="W", created_by=person)
    WorkspaceMembership.objects.create(workspace=ws, user=person, role=WorkspaceMembership.EDITOR)
    conn = Connection.objects.create(
        id=FIXTURE["connection"], app=sf_app(ws, client_id=FIXTURE["client_id"]), provider="salesforce",
        account_id=state["account_id"], account_label=state["account_label"],
        instance_url="https://acme.my.salesforce.com", user=person, sealed=state["sealed"],
        sealed_digest=state["sealed_digest"], owner_key=KEYS["owner_ec"]["jkt"], signer=person,
        owner_public_jwk=KEYS["owner_ec"]["public_jwk"], owner_user_id=str(person.pk), connected_by=person,
        state=Connection.UNSHARED)
    return conn, person


def _client(user):
    c = Client()
    c.force_login(user)
    grant_step_up(c)
    return c


def _shared() -> tuple[Connection, object]:
    conn, person = _world()
    r = _client(person).put(f"/api/connections/{conn.pk}/share", FIXTURE["share"], content_type="application/json")
    assert r.status_code == 200, r.json()
    conn.refresh_from_db()
    return conn, person


def test_the_fixture_names_the_vectors_keys():
    assert KEYS["owner_ec"]["jkt"] == VECTORS["keys"]["owner_ec"]["jkt"]
    assert KEYS["owner_rsa"]["kid"] == VECTORS["keys"]["owner"]["kid"]
    assert FIXTURE["connection"] == VECTORS["statement"]["statement"]["connection"]
    assert FIXTURE["state"]["sealed"].startswith("zks1:") and FIXTURE["state"]["sealed_sig"] is None


def test_the_browser_was_given_the_v3_keys_the_share_route_answers():
    conn, person = _world()
    body = _client(person).get(f"/api/connections/{conn.pk}/share").json()
    assert body["owner_rsa"] == FIXTURE["state"]["owner_rsa"]
    assert body["server"]["rsa"] == FIXTURE["state"]["server"]["rsa"]
    assert body["statement_v"] == 0 and body["sealed"] == FIXTURE["state"]["sealed"]


def test_the_first_v3_share_the_browser_writes_is_accepted_and_canopy_web_opens_it():
    conn, _ = _shared()
    share = FIXTURE["share"]
    st = conn.statement
    assert st == share["statement"] and st["v"] == 3 and conn.statement_version == 1
    assert st["canopy_web"] == KEYS["canopy_web"]["kid"] and st["canopy_web_signer"] == KEYS["canopy_web_signer"]["kid"]
    assert wire_v3.statement_msg(st).decode() == FIXTURE["msg"]
    assert wire_v3.verify_statement(st, share["sig"], KEYS["owner_rsa"]["public_jwk"])
    assert conn.state == Connection.ACTIVE and conn.server_use is True
    assert conn.sealed.startswith("zks3:") and sharing.statement_v(conn) == 3
    assert {(e["kind"], e["target"], e["alg"]) for e in wire_v3.sealed_entries(conn.sealed)} == {
        ("member", OWNER, reg.RSA_OAEP_4096), ("device", KEYS["canopy_web"]["kid"], reg.RSA_OAEP_4096)}
    plain = server_tokens._open_refresh(conn, KEYS["canopy_web"]["kid"])
    assert plain["refresh_token"] == FIXTURE["refresh_token"] and plain["statement_floor"] == 1
    assert plain["owner_key"] == KEYS["owner_ec"]["jkt"]


def test_a_v1_reshare_of_a_v3_connection_is_refused_as_a_downgrade():
    conn, person = _shared()
    v1 = {"account_id": conn.account_id, "agents": [], "connection": str(conn.pk), "endorsers": [],
          "my_computers": [], "v": 1, "version": 2}
    sig = conn_ref.sign_statement(v1, conn_ref._priv(KEYS["owner_ec"]["scalar_hex"]))
    with pytest.raises(WireError) as e:
        sharing.share(conn, user=person, statement=v1, sig=sig, by_jkt=KEYS["owner_ec"]["jkt"], sealed=conn.sealed,
                      sealed_sig=conn.sealed_sig, expect=conn.sealed_digest)
    assert (e.value.status, e.value.code) == (409, "statement_downgrade")
    conn.refresh_from_db()
    assert conn.statement["v"] == 3 and conn.statement_version == 1


def test_the_route_refuses_the_browser_share_replayed():
    conn, person = _shared()
    r = _client(person).put(f"/api/connections/{conn.pk}/share", FIXTURE["share"], content_type="application/json")
    assert r.status_code == 409, r.json()
    assert r.json()["error"] == "statement_stale"
