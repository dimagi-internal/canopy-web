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
