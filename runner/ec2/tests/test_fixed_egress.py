"""Canopy's runners leave from addresses AWS can name, so the labs roles can refuse an agent's session
used anywhere else (connect-labs RunnerEgressIps). No NAT gateway: a single box gets an Elastic IP
associated in place (runner.cfn.yaml FixedEgressIp), and a fleet keeps a pool of its own Elastic IPs
that each member claims at boot (fleet_template.py --egress-addresses, cloud_runner.claim_egress_address).

Pinned: the single box's address is an association, never a property that would replace the
instance; the fleet renders exactly N tagged addresses and their EgressIps output, and tells members
to claim one only when N > 0; a member may associate only its fleet's tagged addresses onto its own
group's instances; a member keeps the one it holds, never takes one in use, and runs on (refused AWS)
when none is free; up.sh and fleet.sh ask for the addresses by default.
"""
from __future__ import annotations

import json
import pathlib
import sys

import yaml

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import fleet_template  # noqa: E402


class _L(yaml.SafeLoader):
    pass


_L.add_multi_constructor("!", lambda loader, suffix, node: {
    suffix: loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode)
    else loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode)
    else loader.construct_mapping(node, deep=True)})


def _load(text: str) -> dict:
    return yaml.load(text, Loader=_L)


def _rendered(n: int) -> dict:
    return _load(fleet_template.render((HERE / "fleet.cfn.yaml").read_text(), (HERE / "runner.cfn.yaml").read_text(),
                                       egress_addresses=n))


def test_a_single_box_gets_its_fixed_address_without_being_replaced():
    t = _load((HERE / "runner.cfn.yaml").read_text())
    assert t["Parameters"]["FixedEgressIp"]["Default"] == "false"
    assoc = t["Resources"]["EgressAddressAssociation"]
    assert assoc["Type"] == "AWS::EC2::EIPAssociation" and assoc["Condition"] == "HasFixedEgressIp"
    assert assoc["Properties"]["InstanceId"] == {"Ref": "Instance"}
    assert not {"NetworkInterfaces", "SubnetId"} & set(t["Resources"]["Instance"]["Properties"])
    assert t["Outputs"]["EgressIp"]["Condition"] == "HasFixedEgressIp"


def test_a_fleet_renders_exactly_its_pool_and_tells_members_to_claim_from_it():
    t = _rendered(3)
    eips = {k: v for k, v in t["Resources"].items() if v["Type"] == "AWS::EC2::EIP"}
    assert sorted(eips) == ["EgressAddress1", "EgressAddress2", "EgressAddress3"]
    for v in eips.values():
        assert {"Key": "canopy-fleet-egress", "Value": {"Ref": "FleetName"}} in v["Properties"]["Tags"]
    assert t["Outputs"]["EgressIps"]["Value"] == {"Join": [",", [{"Ref": f"EgressAddress{k}"} for k in (1, 2, 3)]]}
    user_data = json.dumps(t["Resources"]["LaunchTemplate"])
    assert "RUNNER_FLEET_EGRESS=${FleetName}" in user_data
    # No pool: nothing rendered, nothing claimed, and no NAT gateway or VPC anywhere.
    none = _rendered(0)
    assert not [v for v in none["Resources"].values() if v["Type"] in ("AWS::EC2::EIP", "AWS::EC2::NatGateway",
                                                                        "AWS::EC2::VPC")]
    assert "EgressIps" not in none["Outputs"]
    assert "RUNNER_FLEET_EGRESS" not in json.dumps(none["Resources"]["LaunchTemplate"])


def test_a_member_may_associate_only_its_fleets_addresses_onto_its_own_group():
    role = _rendered(2)["Resources"]["RunnerRole"]["Properties"]["Policies"]
    [claim] = [p for p in role if p["PolicyName"] == "claim-a-fleet-egress-address"]
    statements = claim["PolicyDocument"]["Statement"]
    assoc = [s for s in statements if s["Action"] == "ec2:AssociateAddress"]
    assert {json.dumps(s["Condition"], sort_keys=True) for s in assoc} == {
        json.dumps({"StringEquals": {"aws:ResourceTag/canopy-fleet-egress": {"Ref": "FleetName"}}}, sort_keys=True),
        json.dumps({"StringEquals": {"aws:ResourceTag/aws:autoscaling:groupName": {"Sub": "canopy-fleet-${FleetName}"}}},
                   sort_keys=True)}
    assert {s["Action"] for s in statements} == {"ec2:DescribeAddresses", "ec2:AssociateAddress"}


class _Aws:
    """The aws CLI, answering describe-addresses from `addresses` and associate-address per `refuse`."""

    def __init__(self, addresses, refuse=()):
        self.addresses, self.refuse, self.calls = addresses, set(refuse), []

    def __call__(self, argv, **kw):
        self.calls.append(argv)

        class R:
            returncode, stdout, stderr = 0, "", ""
        r = R()
        if "describe-addresses" in argv:
            r.stdout = json.dumps({"Addresses": self.addresses})
        elif "associate-address" in argv:
            alloc = argv[argv.index("--allocation-id") + 1]
            if alloc in self.refuse:
                r.returncode, r.stderr = 255, "Resource.AlreadyAssociated"
        return r


def _imds(path, **kw):
    return {"/latest/api/token": "t", "/latest/meta-data/instance-id": "i-member",
            "/latest/meta-data/placement/region": "us-east-1"}[path]


def _box(cloud_runner, tmp_path, monkeypatch, fleet="dimagi"):
    env = tmp_path / "box.env"
    env.write_text(f"RUNNER_FLEET_EGRESS={fleet}\n" if fleet else "")
    monkeypatch.setattr(cloud_runner, "BOX_ENV_FILE", env)


def test_a_member_claims_a_free_address_and_never_one_in_use(cloud_runner, tmp_path, monkeypatch):
    _box(cloud_runner, tmp_path, monkeypatch)
    aws = _Aws([{"AllocationId": "a1", "PublicIp": "3.0.0.1", "AssociationId": "x", "InstanceId": "i-other"},
                {"AllocationId": "a2", "PublicIp": "3.0.0.2"}, {"AllocationId": "a3", "PublicIp": "3.0.0.3"}],
               refuse={"a2"})  # another member took a2 a moment ago
    assert cloud_runner.claim_egress_address(run=aws, imds=_imds) == "3.0.0.3"
    tried = [c[c.index("--allocation-id") + 1] for c in aws.calls if "associate-address" in c]
    assert "a1" not in tried and tried[-1] == "a3"
    assert all("--no-allow-reassociation" in c for c in aws.calls if "associate-address" in c)
    assert ["Name=tag:canopy-fleet-egress,Values=dimagi"] == [c[c.index("--filters") + 1] for c in aws.calls
                                                             if "describe-addresses" in c]


def test_a_member_keeps_the_address_it_holds(cloud_runner, tmp_path, monkeypatch):
    _box(cloud_runner, tmp_path, monkeypatch)
    aws = _Aws([{"AllocationId": "a1", "PublicIp": "3.0.0.1", "AssociationId": "x", "InstanceId": "i-member"},
                {"AllocationId": "a2", "PublicIp": "3.0.0.2"}])
    assert cloud_runner.claim_egress_address(run=aws, imds=_imds) == "3.0.0.1"
    assert not [c for c in aws.calls if "associate-address" in c]


def test_no_pool_or_no_free_address_claims_nothing_and_the_member_runs_on(cloud_runner, tmp_path, monkeypatch):
    _box(cloud_runner, tmp_path, monkeypatch, fleet="")
    aws = _Aws([])
    assert cloud_runner.claim_egress_address(run=aws, imds=_imds) == "" and aws.calls == []
    _box(cloud_runner, tmp_path, monkeypatch)
    full = _Aws([{"AllocationId": "a1", "PublicIp": "3.0.0.1", "AssociationId": "x", "InstanceId": "i-other"}])
    assert cloud_runner.claim_egress_address(run=full, imds=_imds) == ""


def test_the_scripts_ask_for_the_addresses_by_default():
    fleet = (HERE / "fleet.sh").read_text()
    assert 'EGRESS_ADDRESSES=${FLEET_EGRESS_ADDRESSES:-$((MAX + WARM))}' in fleet
    assert '--egress-addresses "$EGRESS_ADDRESSES"' in fleet
    assert 'PARAMS+=("FixedEgressIp=${FIXED_EGRESS_IP:-true}")' in (HERE / "up.sh").read_text()
    assert not (HERE / "network.cfn.yaml").exists()
