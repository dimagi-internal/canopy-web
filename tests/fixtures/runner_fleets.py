"""Runner fleets in tests: the fleet's role and group, and a fake of AWS as the scaler
and a join read it (each suite puts it in place as `fleets.get`). Plain helpers, shared
by the fleet suites."""
from __future__ import annotations

from apps.harness import fleets

ROLE = "arn:aws:iam::123456789012:role/canopy-fleet-dimagi"
GROUP = "canopy-fleet-dimagi"
FLEETS = "/api/harness/runner-fleets/"
ECDH = {"kty": "EC", "crv": "P-256",
        "x": "f83OJ3D2xF1Bg8vub9tLe1gHMzV76e8Tus9uPHvRVEU",
        "y": "x_FEzRu9m36HLN_tue659LNpXW6pCyStikYjKIWI5a0"}


def assumed(instance: str, role: str = "canopy-fleet-dimagi") -> str:
    return f"arn:aws:sts::123456789012:assumed-role/{role}/{instance}"


class FakeAws:
    """The group, its warm pool and EC2, as the scaler and a join read them."""

    def __init__(self):
        # instance id → {"state", "group", "lifecycle", "protected"}
        self.instances: dict[str, dict] = {}
        self.desired = 1
        self.calls: list[tuple] = []
        self.deleted = False  # `fleet.sh down` deleted the stack, and the group with it
        self.refused = False  # ... and the stack's policy that let canopy-web read it
        self.reuses = False  # an old group: a used machine goes back to the warm pool

    def add(self, iid, *, lifecycle="InService", state="running", group=GROUP):
        self.instances[iid] = {"state": state, "group": group, "lifecycle": lifecycle, "protected": True}

    def instance(self, iid):
        i = self.instances.get(iid)
        return None if i is None else {"state": i["state"], "group": i["group"], "lifecycle": i["lifecycle"]}

    def group(self, name):
        if self.refused:
            raise fleets.AwsError("describe group: AccessDenied")
        if name != GROUP or self.deleted:
            return None
        return {"desired": self.desired, "reuses": self.reuses, "instances": [
            {"id": k, "lifecycle": v["lifecycle"], "protected": v["protected"]}
            for k, v in self.instances.items() if v["group"] == GROUP]}

    def settle(self) -> list[str]:
        """What Auto Scaling does between ticks when asked for fewer: delete instances in
        service that nothing protects. The ids it deleted."""
        up = [k for k, v in self.instances.items() if v["lifecycle"] == "InService"]
        free = [k for k in up if not self.instances[k]["protected"]][:max(0, len(up) - self.desired)]
        for k in free:
            del self.instances[k]
        return free

    def set_desired(self, name, n):
        self.calls.append(("desired", n))
        self.desired = n

    def protect(self, name, iid, protected):
        self.calls.append(("protect", iid, protected))
        self.instances[iid]["protected"] = protected


# ---- an approved fleet and members joining it (shared by the fleet test modules) ---------

def approved_fleet(org):
    """`org`'s fleet "dimagi", asked for with its PAT and approved in its browser."""
    from apps.harness.models import RunnerFleet
    from tests.fixtures.runner_invitations import _pat_client

    body = {"name": "dimagi", "workspace": "connect", "role_arn": ROLE, "group_name": GROUP,
            "ecdh_public_jwk": ECDH, "min_members": 1, "max_members": 3, "member_turns": 2}
    res = _pat_client(org["pat"]).post(FLEETS, data=body, content_type="application/json")
    assert res.status_code == 201, res.content
    assert org["browser"].post(f"/api/harness/runner-invitations/{res.json()['id']}/approve").status_code == 200
    return RunnerFleet.objects.get(name="dimagi")


def runner_jwk() -> dict:
    """A fresh runner signing key's public JWK."""
    from canopy_sdk.keys import header_jwk
    from cryptography.hazmat.primitives.asymmetric import ec

    from apps.harness import device_keys

    return device_keys.normalize_public_jwk(header_jwk(ec.generate_private_key(ec.SECP256R1())))


def join_as_member(sts, instance, jwk):
    """`instance` joins as a fleet member of one runner holding the fleet's ECDH key."""
    from django.test import Client

    from tests.fixtures.runner_invitations import PAIR, PAIR_HTU, _proof

    sts.arn = assumed(instance)
    name = f"dimagi-{instance.removeprefix('i-')}"
    one = {"name": name, "public_jwk": jwk, "ecdh_public_jwk": ECDH, "ecdh_store": "kms-broker",
           "host": name, "capabilities": {"sessions": True}}
    body = {"name": name, "kind": "cloud", "proof": _proof(PAIR_HTU), "runners": [one]}
    return Client().post(PAIR, data=body, content_type="application/json")
