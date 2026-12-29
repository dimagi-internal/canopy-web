"""A request for an AWS role that could not work is refused before a person is asked (`settings.CANOPY_AWS_ROLE_NEVER`).

Pinned: an asker may name the AWS actions it will call and on what (`actions`); one the role's own policy always
refuses is a 422 `role_can_never` naming the route to use, with nothing filed; one that
depends on its target must name it (`say_on_what`); whatever the declaration does not
settle is filed as before (another machine, a word in the reason, no `actions` at all, which is what
today's canopy CLI sends); and the approver reads what the role can never do.
"""
from __future__ import annotations

import json

import pytest

from apps.agents import aws_grants
from apps.agents.models import Agent, AgentAwsRoleRequest
from apps.approvals.models import ApprovalRequest
from apps.harness.models import Runner, RunnerAccountList, RunnerFleet
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from config.settings import base as shipped
from tests.fixtures.built_once import built_once
from tests.token_helpers import agent_client

pytestmark = pytest.mark.django_db

RW, CONFIG, READ = "labs-readwrite", "labs-config", "labs-read"


@pytest.fixture(autouse=True)
def _custodial(settings):
    """The shipped roles and limits; delivery is another test's subject."""
    settings.CANOPY_AWS_SEALED_ONLY_ROLES = []


@built_once
def w():
    class W:
        pass

    w = W()
    w.ws = a_workspace("dimagi")
    w.owner = a_member(w.ws, email="jj@dimagi.com", role=M.OWNER)
    login = a_member(w.ws, email="ace@dimagi-ai.com", role=M.VIEWER)
    w.ace = Agent.objects.create(slug="ace", name="ACE", workspace=w.ws, owner=w.owner, user=login)
    return w


def _ask(w, role=RW, reason="fix the labs worker", actions=None):
    body = {"role": role, "reason": reason} | ({} if actions is None else {
        "actions": [{"action": a, **({"on": on} if on else {})} for a, on in actions]})
    return agent_client(w.ace).post("/api/agents/ace/aws-role-requests", json.dumps(body),
                                    content_type="application/json")


@pytest.mark.parametrize(("role", "action", "on"), [
    (RW, "ssm:SendCommand", "canopy-fleet-dimagi-1"),
    (RW, "SSM:sendcommand", "Canopy-Fleet-Dimagi-1"),
    (RW, "ssm:StartSession", "canopy-cloud-runner-2"),
    (RW, "autoscaling:SetDesiredCapacity",
     "arn:aws:autoscaling:us-east-1:1:autoScalingGroup:x:autoScalingGroupName/canopy-fleet-dimagi-1"),
    (RW, "cloudformation:UpdateStack", "arn:aws:cloudformation:us-east-1:1:stack/canopy-fleet-dimagi-1/abc"),
    (RW, "iam:PassRole", "role/canopy-fleet-dimagi-1"),
    (RW, "kms:CreateGrant", "alias/canopy-runner-ecdh/box"),
    (RW, "secretsmanager:GetSecretValue", "canopy/cloud-runner/seed"),
    (RW, "iam:CreateAccessKey", ""),
    (RW, "iam:PutRolePolicy", "labs-jj-agent-readwrite"),
    (RW, "cloudtrail:StopLogging", ""),
    (RW, "rds:DeleteDBInstance", "labs-jj-postgres"),
    (RW, "sagemaker:CreateEndpoint", ""),
    (CONFIG, "secretsmanager:GetSecretValue", "labs-jj-app-stripe"),
    (CONFIG, "ecs:ExecuteCommand", "labs-jj-cluster"),
    (CONFIG, "iam:PutRolePolicy", ""),
    (READ, "ecs:RunTask", ""),
    (READ, "secretsmanager:GetSecretValue", ""),
    (READ, "ecs:UpdateService", "labs-jj-web"),
    (READ, "ec2:StopInstances", "i-0ffffffffffffffff"),
    (READ, "ssm:PutParameter", "/labs/x"),
    (READ, "iam:AttachRolePolicy", "labs-web"),
    (RW, "ssm:SendCommand", '["canopy-fleet-dimagi-1"]'),
    (RW, "ssm:ResumeSession", "(canopy-fleet-dimagi-1)"),
    (RW, "ec2:CreateTags", "canopy-fleet-dimagi-1"),
    (RW, "rds:DeleteDBSnapshot", "rds:labs-jj-postgres-2026-12-01"),
    (RW, "budgets:ModifyBudget", ""),
    (RW, "cloudformation:UpdateStack", "labs-jj-cost-guardrails"),
    (CONFIG, "secretsmanager:PutSecretValue", "labs-jj-db-master"),
    (CONFIG, "ecs:UpdateService", "labs-jj-web"),
    (CONFIG, "secretsmanager:PutSecretValue", "labs-jj-app-a, labs-jj-db-master"),
    (CONFIG, "secretsmanager:RestoreSecret", "labs-jj-app-a"),
    (CONFIG, "secretsmanager:PutSecretValue", "stripe"),
    (READ, "secretsmanager:RotateSecret", "x"),
    (READ, "route53:ChangeResourceRecordSets", "x"),
    (READ, "logs:PutRetentionPolicy", "x"),
])
def test_an_action_the_role_always_refuses_is_refused_before_anybody_is_asked(w, role, action, on):
    r = _ask(w, role, actions=[("ecs:DescribeServices", ""), (action, on)])
    assert r.status_code == 422, r.content
    body = r.json()
    assert body["error"] == "role_can_never" and action in body["detail"] and "Instead: " in body["detail"]
    # The canopy CLI retries a 422 with these words as a custodial request.
    assert "sealed key" not in body["detail"] and "delivery" not in body["detail"]
    assert not AgentAwsRoleRequest.objects.exists() and not ApprovalRequest.objects.exists()


def test_a_fleet_machine_named_by_its_instance_id_is_known(w):
    fleet = RunnerFleet.objects.create(name="f1", owner=w.owner, workspace=w.ws, group_name="canopy-fleet-f1",
                                       account_list=RunnerAccountList.objects.create(name="a", owner=w.owner,
                                                                                      workspace=w.ws),
                                       status=RunnerFleet.ACTIVE)
    Runner.objects.create(name="f1-0abc", kind=Runner.CLOUD, owner=w.owner, workspace=w.ws, fleet=fleet,
                          instance_id="i-0abc1234def567890")
    Runner.objects.create(name="cloud-zdr-1", kind=Runner.CLOUD, owner=w.owner, workspace=w.ws,
                          instance_id="i-0bbb1234def567890")
    Runner.objects.create(name="a-laptop", kind=Runner.LOCAL, owner=w.owner, workspace=w.ws)
    for on in ("arn:aws:ec2:us-east-1:1:instance/i-0abc1234def567890", "f1-0abc", "F1", "tag:Name=canopy-fleet-f1",
               "i-0ffffffffffffffff, i-0abc1234def567890", "cloud-zdr-1", "i-0bbb1234def567890"):
        r = _ask(w, actions=[("ssm:SendCommand", on)])
        assert r.status_code == 422 and r.json()["error"] == "role_can_never", on
    assert _ask(w, actions=[("ssm:SendCommand", "a-laptop")]).status_code == 201


def test_an_action_that_depends_on_its_target_must_name_one(w):
    """Else the approver is asked for something AWS may always refuse."""
    for on in (" ", "*", "[]", "arn:aws:ec2:us-east-1:1:instance/*", "a fleet machine"):
        r = _ask(w, actions=[("logs:StartQuery", ""), ("ssm:SendCommand", on)])
        assert r.status_code == 422 and r.json()["error"] == "say_on_what" and "ssm:SendCommand=" in r.json()["detail"], on
    assert _ask(w, CONFIG, actions=[("secretsmanager:PutSecretValue", "")]).json()["error"] == "say_on_what"
    assert not AgentAwsRoleRequest.objects.exists() and not ApprovalRequest.objects.exists()


@pytest.mark.parametrize(("role", "action", "on"), [
    (RW, "ssm:SendCommand", "i-0ffffffffffffffff"),              # a machine that is no runner
    (RW, "ssm:SendCommand", "my-canopy-fleet-test"),
    (RW, "autoscaling:DescribeAutoScalingGroups", "canopy-fleet-dimagi-1"),
    (RW, "cloudformation:DescribeStacks", "canopy-fleet-dimagi-1"),
    (RW, "iam:PassRole", "labs-jj-agent-pgclient-exec"),
    (RW, "secretsmanager:GetSecretValue", "labs-jj-app-stripe"),
    (RW, "rds:DeleteDBInstance", "labs-jj-agent-copy"),
    # Code on the production database: labs-readwrite may, in an emergency (canopy's gating baseline).
    (RW, "ecs:ExecuteCommand", "labs-jj-cluster"),
    (RW, "ecs:RunTask", "labs-jj-cluster"),
    (CONFIG, "secretsmanager:PutSecretValue", "labs-jj-app-stripe"),
    (CONFIG, "secretsmanager:PutSecretValue", "arn:aws:secretsmanager:us-east-1:1:secret:labs-jj-app-stripe-AbCdEf"),
    (RW, "rds:DeleteDBSnapshot", "labs-jj-agent-before-migration"),
    (RW, "cloudformation:CreateChangeSet", "labs-jj-web"),
    (CONFIG, "secretsmanager:PutSecretValue", "labs-jj-app-stripe in us-east-1"),
    (CONFIG, "secretsmanager:PutSecretValue", "Secret: labs-jj-app-stripe (version 2) for labs-jj-web"),
    (RW, "rds:DeleteDBSnapshot", "labs-jj-agent-copy (made 2026-12-01)"),
    (RW, "kms:ListKeys", ""),
    (RW, "secretsmanager:GetRandomPassword", ""),
    (READ, "logs:StartQuery", ""),
])
def test_an_action_the_role_may_take_is_filed(w, role, action, on):
    assert _ask(w, role, actions=[(action, on)]).status_code == 201


@pytest.mark.parametrize("reason", [
    "ssm send-command to canopy-fleet-dimagi-1", "the runner machines are fine, this is about the labs worker"])
def test_the_reason_alone_never_refuses(w, reason):
    """Prose is the approver's to judge; a CLI that sends no `actions` works as before."""
    r = _ask(w, reason=reason)
    assert r.status_code == 201, r.content


def test_actions_are_exact_names(w):
    for bad in ("ssm:*", "SendCommand", "run a command"):
        assert _ask(w, actions=[(bad, "")]).status_code == 422
    assert not AgentAwsRoleRequest.objects.exists()


@pytest.mark.parametrize("role", [RW, CONFIG, READ])
def test_the_approver_and_the_asker_read_what_the_role_can_never_do(w, role):
    r = _ask(w, role)
    assert r.status_code == 201, r.content
    limits = [rule["what"] for rule in shipped.CANOPY_AWS_ROLE_NEVER[role]]
    (line,) = [x for x in ApprovalRequest.objects.get().plan if x.startswith(f"What {role} can never do")]
    assert limits and all(what in line for what in limits)
    assert r.json()["role_never"] == limits


def test_every_vended_role_declares_its_limits_and_the_route_instead():
    assert set(shipped.CANOPY_AWS_ROLE_NEVER) == set(shipped.CANOPY_AWS_ROLES)
    for role, rules in shipped.CANOPY_AWS_ROLE_NEVER.items():
        assert rules, role
        for rule in rules:
            assert rule["what"] and rule["instead"] and rule["denies"], (role, rule)
            for deny in rule["denies"]:
                assert set(deny) <= {"actions", "except", "on", "only_on"} and all(":" in a for a in deny["actions"]), deny


def test_a_role_with_no_declaration_refuses_nothing(w, settings):
    settings.CANOPY_AWS_ROLE_NEVER = {}
    assert aws_grants.never(RW) == []
    assert _ask(w, actions=[("ssm:SendCommand", "canopy-fleet-dimagi-1")]).status_code == 201
    assert not any("can never do" in x for x in ApprovalRequest.objects.get().plan)
