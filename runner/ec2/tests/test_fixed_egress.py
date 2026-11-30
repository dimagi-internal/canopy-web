"""Canopy's runners leave from addresses AWS can name (network.cfn.yaml, runner.cfn.yaml FixedEgressIp,
fleet.cfn.yaml VpcId/SubnetIds), so the labs roles can limit agents' sessions to them (connect-labs
RunnerEgressIps).

Pinned: the members' subnets have no public addresses and route only through the one NAT gateway,
whose Elastic IP is the stack's EgressIp; S3 goes through a gateway endpoint on those subnets; a
single box's fixed address is an association, never a property that would replace the instance; a
fleet in the network launches in its subnets and SG VPC, and in the default VPC exactly as before;
fleet.sh and up.sh pass the network and the fixed address.
"""
from __future__ import annotations

import pathlib

import yaml

HERE = pathlib.Path(__file__).resolve().parent.parent


class _L(yaml.SafeLoader):
    pass


_L.add_multi_constructor("!", lambda loader, suffix, node: {
    suffix: loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode)
    else loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode)
    else loader.construct_mapping(node, deep=True)})


def _load(name: str) -> dict:
    return yaml.load((HERE / name).read_text(), Loader=_L)


def _of(t: dict, kind: str) -> dict:
    return {k: v for k, v in t["Resources"].items() if v["Type"] == kind}


def test_the_members_leave_only_through_one_fixed_address():
    t = _load("network.cfn.yaml")
    subnets = _of(t, "AWS::EC2::Subnet")
    assert all(s["Properties"]["MapPublicIpOnLaunch"] is False for s in subnets.values())
    [nat] = _of(t, "AWS::EC2::NatGateway").values()
    assert nat["Properties"]["AllocationId"] == {"GetAtt": "EgressAddress.AllocationId"}
    assert nat["Properties"]["SubnetId"] == {"Ref": "PublicSubnet"}
    routes = {k: v["Properties"] for k, v in _of(t, "AWS::EC2::Route").items()}
    assert routes["PrivateDefaultRoute"] == {"RouteTableId": {"Ref": "PrivateRoutes"},
                                             "DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": {"Ref": "NatGateway"}}
    private = {v["Properties"]["SubnetId"]["Ref"] for v in _of(t, "AWS::EC2::SubnetRouteTableAssociation").values()
               if v["Properties"]["RouteTableId"] == {"Ref": "PrivateRoutes"}}
    assert private == {"PrivateSubnetA", "PrivateSubnetB"}
    [s3] = _of(t, "AWS::EC2::VPCEndpoint").values()
    assert s3["Properties"]["VpcEndpointType"] == "Gateway" and s3["Properties"]["RouteTableIds"] == [{"Ref": "PrivateRoutes"}]
    assert t["Outputs"]["EgressIp"]["Value"] == {"Ref": "EgressAddress"}
    assert set(t["Outputs"]) == {"VpcId", "SubnetIds", "EgressIp"}


def test_a_single_box_gets_its_fixed_address_without_being_replaced():
    t = _load("runner.cfn.yaml")
    assert t["Parameters"]["FixedEgressIp"]["Default"] == "false"
    assoc = t["Resources"]["EgressAddressAssociation"]
    assert assoc["Type"] == "AWS::EC2::EIPAssociation" and assoc["Condition"] == "HasFixedEgressIp"
    assert assoc["Properties"]["InstanceId"] == {"Ref": "Instance"}
    # Nothing on the instance itself changes (a NetworkInterfaces/SubnetId change would replace it).
    assert not {"NetworkInterfaces", "SubnetId"} & set(t["Resources"]["Instance"]["Properties"])
    assert t["Outputs"]["EgressIp"]["Condition"] == "HasFixedEgressIp"


def test_a_fleet_in_the_network_launches_in_its_subnets_and_otherwise_as_before():
    t = _load("fleet.cfn.yaml")
    assert t["Parameters"]["VpcId"]["Default"] == "" and t["Parameters"]["SubnetIds"]["Default"] == ""
    group = t["Resources"]["Group"]["Properties"]
    assert group["VPCZoneIdentifier"] == {"If": ["InRunnerNetwork", {"Ref": "SubnetIds"}, {"Ref": "AWS::NoValue"}]}
    assert group["AvailabilityZones"]["If"][0] == "InRunnerNetwork"
    assert group["AvailabilityZones"]["If"][1] == {"Ref": "AWS::NoValue"}
    sg = t["Resources"]["SecurityGroup"]["Properties"]
    assert sg["VpcId"] == {"If": ["InRunnerNetwork", {"Ref": "VpcId"}, {"Ref": "AWS::NoValue"}]}


def test_the_scripts_pass_the_network_and_the_fixed_address():
    fleet = (HERE / "fleet.sh").read_text()
    assert 'PARAMS+=("VpcId=$NET_VPC" "SubnetIds=$(network_output SubnetIds)")' in fleet
    assert "canopy-runner-network" in fleet
    assert 'PARAMS+=("FixedEgressIp=${FIXED_EGRESS_IP:-true}")' in (HERE / "up.sh").read_text()
