"""An approved runner fleet with one member machine, and its approval by an admin of its
organisation signed with their own vault key (`apps/harness/fleet_charters.py`). Shared by the
fleet charter and new-key suites; `aws` and `world` are fixtures a suite imports."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from django.utils import timezone

from apps.agents.models import Agent, AgentVaultWrap
from apps.common import crypto_registry
from apps.harness import device_keys, fleet_charters, fleets
from apps.harness.models import FleetCharter, Runner, RunnerAssignment, RunnerDeviceKey
from apps.passkeys.models import UserVaultKeyset
from tests.fixtures.runner_fleets import ECDH, FLEETS, FakeAws, approved_fleet, join_as_member, runner_jwk
from tests.fixtures.runner_invitations import make_org

I1, I2 = "i-0123456789abcdef0", "i-0fedcba9876543210"


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _signer():
    priv = ec.generate_private_key(ec.SECP256R1())
    nums = priv.public_key().public_numbers()
    jwk = {"kty": "EC", "crv": "P-256", "x": _b64u(nums.x.to_bytes(32, "big")),
           "y": _b64u(nums.y.to_bytes(32, "big"))}
    return priv, jwk


def _sign(priv, msg: str) -> str:
    r, s = decode_dss_signature(priv.sign(msg.encode(), ec.ECDSA(hashes.SHA256())))
    return _b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


@pytest.fixture
def aws(monkeypatch):
    fake = FakeAws()
    monkeypatch.setattr(fleets, "get", lambda region: fake)
    return fake


def _member(sts, aws, instance):
    from django.core.cache import cache

    aws.add(instance)
    cache.clear()
    res = join_as_member(sts, instance, runner_jwk())
    assert res.status_code == 201, res.content
    runner = Runner.objects.get(pk=res.json()["runner_id"])
    return runner, RunnerDeviceKey.objects.get(pk=res.json()["device_keys"][runner.name])


@pytest.fixture
def world(sts, aws):
    org = make_org()
    fleet = approved_fleet(org)
    one, k1 = _member(sts, aws, I1)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=org["ws"], owner=org["user"])
    RunnerAssignment.objects.create(agent=hal, runner=one, rank=0)
    fleets.sync_routing(fleet, list(fleet.members.all()))
    Agent.objects.filter(pk=hal.pk).update(zk_kv=1)
    hal.refresh_from_db()
    priv, jwk = _signer()
    UserVaultKeyset.objects.create(user=org["user"], public_jwk=jwk, seals=[])
    AgentVaultWrap.objects.create(agent=hal, kv=1, kind=AgentVaultWrap.MEMBER, user=org["user"],
                                  wrap={"alg": "ecdh-es", "epk": "x", "n": "y", "ct": "z"})
    return {"org": org, "fleet": fleet, "hal": hal, "key": k1, "priv": priv, "jwk": jwk}


def _offer(world, client=None) -> dict:
    res = (client or world["org"]["browser"]).get(f"{FLEETS}{world['fleet'].pk}/charter")
    assert res.status_code == 200, res.content
    return res.json()[0]


def _approve(world, client=None, *, tamper: str = "", issued_at: str | None = None):
    o = _offer(world, client)
    issued = issued_at or o["issued_at"]
    statement = o["statement"].rsplit("|", 1)[0] + f"|{issued}"
    sig = _sign(world["priv"], statement + tamper)
    return (client or world["org"]["browser"]).post(
        f"{FLEETS}{world['fleet'].pk}/charter",
        data={"issued_at": issued, "by_jkt": device_keys.thumbprint(world["jwk"]), "sig": sig},
        content_type="application/json")


_V3 = json.loads((Path(__file__).parent.parent.parent / "docs/vault/zk-v3/zk_v3_vectors.json").read_text())["inputs"]
RSA, OTHER_RSA = ({k: _V3[f"rsa_{who}_private_jwk"][k] for k in ("kty", "n", "e")} for who in ("device", "user"))


def _give_rsa(world, jwk=RSA, approved=True):
    f = world["fleet"]
    f.refresh_from_db()
    f.rsa_public_jwk, f.rsa_approved_at = jwk, timezone.now() if approved else None
    f.save()


def _approve_rsa(world, *, kid=None, sig_of=None, priv=None, client=None):
    c = FleetCharter.objects.filter(withdrawn_at__isnull=True).first()
    kid = kid or crypto_registry.kid(RSA)
    msg = fleet_charters.rsa_msg(tree_root="connect", fleet_id=world["fleet"].pk, ecdh_jkt=device_keys.thumbprint(ECDH),
                                 rsa_kid=kid, sig=sig_of or (c.sig if c else "none"))
    return (client or world["org"]["browser"]).post(
        f"{FLEETS}{world['fleet'].pk}/charter/rsa",
        data={"rsa_kid": kid, "by_jkt": device_keys.thumbprint(world["jwk"]), "sig": _sign(priv or world["priv"], msg)},
        content_type="application/json")
