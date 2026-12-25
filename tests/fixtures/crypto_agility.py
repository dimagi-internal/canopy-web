"""The crypto-agility world, shared by its suites: the zk-v3 reference and vectors
(docs/vault/zk-v3/), the vectors' RSA keys, and a zero-knowledge agent with one approved
machine and one person who holds a vault key (docs/architecture/vault-crypto.md)."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.harness import device_keys
from apps.harness.models import Runner, RunnerAssignment, RunnerDeviceKey
from apps.passkeys.models import Passkey, UserVaultKeyset
from apps.passkeys.testing import grant_step_up
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.access_helpers import editors_run
from tests.token_helpers import pat_token

ZK3_DIR = Path(__file__).resolve().parents[2] / "docs" / "vault" / "zk-v3"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


#: The normative zk-v3 reference (docs/vault/zk-v3/zk_v3_reference.py) and its vectors.
v3 = _load(ZK3_DIR / "zk_v3_reference.py", "zk_v3_reference_fixture")
V3 = json.loads((ZK3_DIR / "zk_v3_vectors.json").read_text())
I, O = V3["inputs"], V3["outputs"]
RSA_DEVICE_JWK = {k: I["rsa_device_private_jwk"][k] for k in ("kty", "n", "e")}
RSA_USER_JWK = {k: I["rsa_user_private_jwk"][k] for k in ("kty", "n", "e")}


def header_jwk(key) -> dict:
    from canopy_sdk.keys import header_jwk as _h  # noqa: PLC0415 — as the zk suite reads it

    return _h(key)


@pytest.fixture
def zk_world(client):
    """eva, zero-knowledge at kv 0; jj owns it, holds a passkey-sealed vault key (one v1
    seal), and owns `box`, whose approved Secure Enclave key has an ECDH key."""
    f = SimpleNamespace()
    f.user = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    f.ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=f.user)
    WorkspaceMembership.objects.create(workspace=f.ws, user=f.user, role=WorkspaceMembership.OWNER)
    f.agent = Agent.objects.create(slug="eva", name="Eva", workspace=f.ws, owner=f.user)
    editors_run(f.agent)
    f.runner = Runner.objects.create(name="box", kind=Runner.CLOUD, owner=f.user, status=Runner.ONLINE,
                                     workspace=f.ws, last_heartbeat_at=timezone.now(), capabilities={})
    RunnerAssignment.objects.create(agent=f.agent, runner=f.runner, rank=0)
    client.force_login(f.user)
    grant_step_up(client)
    f.client = client
    f.pat = pat_token(f.user)
    sign, ecdh = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    res = Client().post("/api/runner-device-keys/", data={
        "runner": str(f.runner.pk), "public_jwk": header_jwk(sign), "kind": "secure-enclave", "label": "mbp",
        "ecdh_public_jwk": v3.ec_jwk(ecdh.public_key())}, content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {f.pat}")
    assert res.status_code == 201, res.content
    f.device = RunnerDeviceKey.objects.get(pk=res.json()["id"])
    assert client.post(f"/api/runner-device-keys/{f.device.pk}/approve").status_code == 200
    f.device.refresh_from_db()
    f.passkey = Passkey.objects.create(user=f.user, credential_id=v3.b64u(b"cred-1"), public_key=b"x",
                                       prf_enabled=True)
    f.member_priv = ec.generate_private_key(ec.SECP256R1())
    scalar = f.member_priv.private_numbers().private_value.to_bytes(32, "big")
    info = f"canopy-vault/v1/user-key|{f.user.pk}|{f.passkey.credential_id}"
    # A v1 seal (zk-v1 §4): the scalar alone, under some PRF output; only its shape reaches canopy-web.
    n = os.urandom(12)
    seal = {"alg": "prf", "cred": f.passkey.credential_id, "s": v3.b64u(os.urandom(16)), "n": v3.b64u(n),
            "ct": v3.b64u(AESGCM(os.urandom(32)).encrypt(n, scalar, info.encode()))}
    f.keyset = UserVaultKeyset.objects.create(user=f.user, public_jwk=v3.ec_jwk(f.member_priv.public_key()),
                                              seals=[seal])
    return f


def add_machine(f, name: str):
    """A second cloud runner serving `f.agent`, owned by `f.user`, with an approved software
    ECDH key. Returns `(device key row, its ECDH private key)`."""
    runner = Runner.objects.create(name=name, kind=Runner.CLOUD, owner=f.user, status=Runner.ONLINE,
                                   workspace=f.ws, last_heartbeat_at=timezone.now(), capabilities={})
    RunnerAssignment.objects.create(agent=f.agent, runner=runner, rank=1)
    priv = ec.generate_private_key(ec.SECP256R1())
    jwk = v3.ec_jwk(priv.public_key())
    row = RunnerDeviceKey.objects.create(
        runner=runner, kind=RunnerDeviceKey.SOFTWARE, status=RunnerDeviceKey.ACTIVE, jkt=f"sig-{name}",
        public_jwk={}, ecdh_public_jwk=jwk, ecdh_jkt=device_keys.thumbprint(jwk), ecdh_approved_at=timezone.now())
    return row, priv


def give_person_rsa(w) -> None:
    """The world's person holds the vectors' RSA key, bound to their EC vault key."""
    ks = UserVaultKeyset.objects.get(user=w.user)
    ks.rsa_public_jwk, ks.rsa_kid = RSA_USER_JWK, I["rsa_user_kid"]
    ks.rsa_binding = v3.rsa_binding(w.member_priv, str(w.user.pk), RSA_USER_JWK)
    ks.save()
