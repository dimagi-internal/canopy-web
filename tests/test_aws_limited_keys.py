"""Keys an agent gets for named AWS actions carry an STS session policy that refuses every other call
(`apps/agents/aws_limits.py`), whoever makes them."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from django.utils import timezone

from apps.agents import aws_limits
from apps.agents.models import AgentAwsRoleRequest
from apps.approvals.models import ApprovalRequest
from tests import test_aws_grant_conversations as conversations
from tests.fixtures.passkey_confirm import approve_approval

pytestmark = pytest.mark.django_db

#: Its world, its fake STS and its call for keys.
w, sts, _creds = conversations.w, conversations.sts, conversations._creds

INSTANCE = "arn:aws:ec2:us-east-1:858923557655:instance/i-0abc1234def567890"


def _ask(c, *actions, **kw):
    body = {"role": "labs-readwrite", "reason": "restart the worker",
            "actions": [{"action": a, "on": on} for a, on in actions]} | kw
    return c.post("/api/agents/ace/aws-role-requests", json.dumps(body), content_type="application/json")


def _granted(w, c, *actions, **kw):
    r = _ask(c, *actions, **kw)
    assert r.status_code == 201, r.content
    done = approve_approval(w.owner, r.json()["approval_id"])
    assert done.status_code == 200 and done.json()["status"] == "done", done.content
    return r.json()


def _policy(call):
    return json.loads(call["Policy"])["Statement"]


def test_keys_for_one_command_on_one_server_can_do_nothing_else(w, sts):
    a = w.talk()
    _granted(w, a, ("ssm:SendCommand", INSTANCE))
    assert _creds(a).status_code == 200
    (call,) = sts.calls
    assert _policy(call) == [{"Effect": "Allow", "Action": ["ssm:SendCommand"],
                              "Resource": [INSTANCE, "arn:aws:ssm:*:*:document/*"]}]


# --- the policy ----------------------------------------------------------------------------------

ACCOUNT = "858923557655"
DOCUMENT = f"arn:aws:ssm:us-east-1:{ACCOUNT}:document/restart"
DOCUMENTS = "arn:aws:ssm:*:*:document/*"
SERVICE = f"arn:aws:ecs:us-east-1:{ACCOUNT}:service/labs-jj-cluster/labs-jj-web"
TASK = f"arn:aws:ecs:us-east-1:{ACCOUNT}:task/labs-jj-cluster/0abc"
SECRET = f"arn:aws:secretsmanager:us-east-1:{ACCOUNT}:secret:labs-jj-app-stripe"
GROUP = f"arn:aws:logs:us-east-1:{ACCOUNT}:log-group:/labs/web"


@pytest.mark.parametrize(("action", "on", "resources", "exact"), [
    ("ssm:SendCommand", INSTANCE, [INSTANCE, DOCUMENTS], True),
    ("SSM:sendcommand", f"{INSTANCE}, {DOCUMENT}", [INSTANCE, DOCUMENT], True),
    ("ec2:StopInstances", "i-0abc1234def567890", ["arn:aws:ec2:*:*:instance/i-0abc1234def567890"], True),
    ("ecs:UpdateService", SERVICE, [SERVICE], True),
    ("ecs:ExecuteCommand", TASK, [TASK, f"arn:aws:ecs:us-east-1:{ACCOUNT}:cluster/labs-jj-cluster"], True),
    ("ecs:ExecuteCommand", f"arn:aws:ecs:us-east-1:{ACCOUNT}:task/prod*",
     [f"arn:aws:ecs:us-east-1:{ACCOUNT}:task/prod*", "arn:aws:ecs:*:*:cluster/*"], True),
    ("ecs:RunTask", f"arn:aws:ecs:us-east-1:{ACCOUNT}:task-definition/labs-jj-web",
     [f"arn:aws:ecs:us-east-1:{ACCOUNT}:task-definition/labs-jj-web",
      f"arn:aws:ecs:us-east-1:{ACCOUNT}:task-definition/labs-jj-web:*"], True),
    ("secretsmanager:PutSecretValue", SECRET, [SECRET, SECRET + "-??????"], True),
    ("logs:PutRetentionPolicy", GROUP, [GROUP, GROUP + ":*"], True),
    ("s3:GetObject", "arn:aws:s3:::labs-exports/2026/*", ["arn:aws:s3:::labs-exports/2026/*"], True),
    ("newservice:DoThing", "arn:aws:newservice:us-east-1:1:thing/x", ["arn:aws:newservice:us-east-1:1:thing/x"], True),
    ("ecs:UpdateService", "labs-jj-web", ["*"], False),          # a name is not an ARN
    ("ecs:UpdateService", "", ["*"], False),
    ("ec2:DescribeInstances", INSTANCE, ["*"], False),           # AWS cannot limit it, so the ARN would refuse it
    ("ssm:GetCommandInvocation", "", ["*"], False),
])
def test_what_each_action_is_held_to(action, on, resources, exact):
    (limit,) = aws_limits.limits_for([(action, on)])
    assert (limit["resources"], limit["exact"]) == (resources, exact)
    assert ("anything in the account" in aws_limits.says(limit)) is not exact


@pytest.mark.parametrize(("action", "on", "error"), [
    ("ssm:SendCommand", DOCUMENT, "say_on_what"),                       # which server?
    ("ec2:AttachVolume", INSTANCE, "say_on_what"),                      # which volume?
    ("ecs:UpdateService", INSTANCE, "wrong_target"),
    ("s3:ListBucket", "arn:aws:s3:::labs-exports/*", "wrong_target"),
    ("s3:GetObject", "arn:aws:s3:::labs-exports", "wrong_target"),
    ("ecs:UpdateService", f"{SERVICE} and labs-jj-worker", "on_is_mixed"),
    ("ec2:StopInstances", "i-0abc1234def567890, the web box", "on_is_mixed"),
    ("ecs:UpdateService", "arn:aws:*:*:*:*", "not_an_arn"),
    ("ecs:UpdateService", "arn:*", "not_an_arn"),
    ("s3:GetObject", "arn:aws:s3:::pub/https://x.example/approve", "not_an_arn"),
    ("s3:GetObject", "arn:aws:s3:::pub/" + "x" * 500, "not_an_arn"),
    ("ec2:RunInstances", ", ".join(f"arn:aws:ec2:us-east-1:*:{kind}/*" for kind in (
        "image", "instance", "network-interface", "security-group", "subnet")), "say_on_what"),   # and the volume it makes
    ("iam:PassRole", "arn:aws:iam::1:role/${aws:username}", "on_is_mixed"),
    ("s3:GetObject", "arn:aws:s3:::labs-exports/$", None),
])
def test_an_arn_aws_would_refuse_the_call_for_is_refused_first(action, on, error):
    if error is None:
        assert aws_limits.limits_for([(action, on)])
        return
    with pytest.raises(aws_limits.LimitError) as refused:
        aws_limits.limits_for([(action, on)])
    assert refused.value.error == error


def test_no_arn_is_ever_widened_to_everything():
    """Every action AWS can limit, given one ARN of a kind it takes: held to it or refused, never allowed on anything."""
    for service, entry in aws_limits._reference().items():
        for action, kinds in entry["actions"].items():
            for kind in kinds.replace("!", "").split():
                if kind not in entry["arns"]:
                    continue
                arn = entry["arns"][kind].replace("*", "7")
                try:
                    (limit,) = aws_limits.limits_for([(f"{service}:{action}", arn)])
                except aws_limits.LimitError:
                    continue
                assert limit["exact"] and "*" not in limit["resources"] and arn in limit["resources"], (service, action)


def test_actions_on_the_same_targets_share_a_statement_and_order_does_not_matter():
    a, b, c = ("ecs:UpdateService", SERVICE), ("ecs:DescribeServices", SERVICE), ("ssm:SendCommand", INSTANCE)
    limits = aws_limits.limits_for([a, b, c, a])
    assert limits == aws_limits.limits_for([c, b, a])
    assert json.loads(aws_limits.session_policy(limits))["Statement"] == [
        {"Effect": "Allow", "Action": ["ecs:DescribeServices", "ecs:UpdateService"], "Resource": [SERVICE]},
        {"Effect": "Allow", "Action": ["ssm:SendCommand"], "Resource": [INSTANCE, DOCUMENTS]}]
    assert aws_limits.session_policy([]) == ""


def test_one_action_named_twice_is_one_limit_as_aws_reads_it():
    """AWS checks each target by itself: server A with document 1 and server B with document 2 allow document 2 on A."""
    other = INSTANCE[:-1] + "1"
    second = DOCUMENT + "-2"
    (limit,) = aws_limits.limits_for([("ssm:SendCommand", f"{INSTANCE},{DOCUMENT}"), ("ssm:SendCommand", f"{other},{second}")])
    assert set(limit["resources"]) == {INSTANCE, DOCUMENT, other, second}
    assert all(arn in aws_limits.says(limit) for arn in limit["resources"])
    (limit,) = aws_limits.limits_for([("s3:GetObject", "arn:aws:s3:::a/*"), ("s3:GetObject", "the exports")])
    assert limit["resources"] == ["*"] and not limit["exact"] and "on anything in the account" in aws_limits.says(limit)


@pytest.mark.parametrize(("action", "further"), [
    ("ssm:UpdateAssociation", True), ("autoscaling:StartInstanceRefresh", True), ("codebuild:StartBuild", True),
    ("states:StartExecution", True), ("iam:DeleteRolePolicy", True), ("sts:AssumeRole", True), ("ssm:GetParameter", True),
    ("secretsmanager:GetSecretValue", True), ("s3:PutBucketPolicy", True), ("ec2:StopInstances", False),
    ("ecs:DescribeServices", False), ("logs:PutRetentionPolicy", False), ("iam:GetRolePolicy", False),
    ("rds:CreateDBSnapshot", False), ("rds:AddRoleToDBInstance", True), ("secretsmanager:RotateSecret", True),
    ("logs:PutSubscriptionFilter", True), ("redshift:GetClusterCredentials", True), ("secretsmanager:PutSecretValue", False)])
def test_what_may_set_something_else_off_is_said(action, further):
    assert aws_limits.reaches_further(aws_limits.limits_for([(action, "")])) == ([action] if further else [])


def test_the_asker_is_told_what_some_calls_also_need():
    def told(*action):
        return aws_limits.tell_asker("labs-readwrite", aws_limits.limits_for([action]))
    assert "ssm:StartSession (document)" in told("ssm:StartSession", INSTANCE)
    assert "more kinds" not in told("s3:GetObject", "arn:aws:s3:::a/b") + told("ssm:SendCommand", INSTANCE)
    assert "and others)" in told("ec2:CreateTags", INSTANCE)


def test_a_misspelt_case_is_still_the_same_action():
    (limit,) = aws_limits.limits_for([("batch:SubmitJob", "arn:aws:batch:us-east-1:1:job-queue/x"), ("batch:submitjob", "")])
    assert limit["resources"] == ["*"]


def test_a_tasks_own_cluster_is_allowed_whatever_cluster_was_named():
    cluster = f"arn:aws:ecs:us-east-1:{ACCOUNT}:cluster/"
    (limit,) = aws_limits.limits_for([("ecs:ExecuteCommand", f"{TASK}, {cluster}other")])
    assert limit["resources"] == [TASK, cluster + "other", cluster + "labs-jj-cluster"] and "its cluster" in aws_limits.says(limit)


@pytest.mark.parametrize(("action", "on", "title"), [
    ("secretsmanager:GetSecretValue", "app", "secretsmanager:GetSecretValue on anything"),
    ("ec2:TerminateInstances", "arn:aws:ec2:*:*:instance/i-*", "ec2:TerminateInstances by a pattern"),
    ("ec2:TerminateInstances", INSTANCE, "ec2:TerminateInstances"),
    ("foo:" + "A" * 120, "", "foo:" + "A" * 45 + "… on anything")])
def test_the_title_says_how_loosely_an_action_is_held(w, sts, action, on, title):
    card = _ask(w.talk(), (action, on)).json()
    said = ApprovalRequest.objects.get(pk=card["approval_id"]).title
    assert said == f"Let ACE call {title} with the AWS role labs-readwrite for 1 hour"


# --- asking ---------------------------------------------------------------------------------------


def test_limits_too_long_for_aws_are_refused_before_anybody_is_asked(w, sts):
    a = w.talk()
    r = _ask(a, *[("ecs:UpdateService", f"{SERVICE}-{'x' * 60}-{n}") for n in range(20)])
    assert r.status_code == 422 and r.json()["error"] == "limits_too_long", r.content
    assert "2048" in r.json()["detail"] and "two requests" in r.json()["detail"]
    r = _ask(a, ("ecs:UpdateService", INSTANCE))
    assert r.status_code == 422 and r.json()["error"] == "wrong_target" and "service (arn:aws:ecs" in r.json()["detail"]
    assert not AgentAwsRoleRequest.objects.exists() and not ApprovalRequest.objects.exists()


def test_the_answer_says_what_the_keys_can_do(w, sts):
    card = _ask(w.talk(), ("ssm:SendCommand", INSTANCE), ("ecs:UpdateService", "labs-jj-web")).json()
    assert [(each["action"], each["exact"]) for each in card["limits"]] == [("ecs:UpdateService", False), ("ssm:SendCommand", True)]
    assert "new request" in card["keys_can"] and "no ARN was given: ecs:UpdateService." in card["keys_can"]
    none = _ask(w.talk(title="Another")).json()
    assert none["limits"] == [] and "everything labs-readwrite can do" in none["keys_can"]


def test_asking_for_other_actions_is_another_request(w, sts):
    a = w.talk()
    first = _ask(a, ("ssm:SendCommand", INSTANCE), ("ssm:GetCommandInvocation", ""))
    same = _ask(a, ("ssm:GetCommandInvocation", ""), ("ssm:SendCommand", INSTANCE))
    assert (first.status_code, same.status_code) == (201, 200) and same.json()["id"] == first.json()["id"]
    others = [_ask(a, ("ecs:UpdateService", SERVICE)), _ask(a)]
    assert [r.status_code for r in others] == [201, 201]
    assert len({first.json()["id"], *(r.json()["id"] for r in others)}) == 3


# --- which grant answers ----------------------------------------------------------------------------


def _actions(call):
    return [action for each in _policy(call) for action in each["Action"]] if "Policy" in call else None


def test_two_narrow_grants_are_never_added_together(w, sts):
    a = w.talk()
    first = _granted(w, a, ("ssm:SendCommand", INSTANCE), minutes=480)   # ends last
    second = _granted(w, a, ("ecs:UpdateService", SERVICE))
    r = _creds(a).json()
    assert r["grant"] == second["id"] and _actions(sts.calls[-1]) == ["ecs:UpdateService"]
    assert r["limits"] == [f"ecs:UpdateService, only on {SERVICE}"]
    # The other by its number, and only while it is this conversation's and live.
    def pick(c, grant):
        return c.post("/api/agents/ace/aws-credentials", json.dumps({"role": "labs-readwrite", "grant": grant}),
                      content_type="application/json")
    assert pick(a, first["id"]).status_code == 200 and _actions(sts.calls[-1]) == ["ssm:SendCommand"]
    assert pick(w.talk(title="Another"), first["id"]).status_code == 403
    a.delete(f"/api/agents/ace/aws-role-requests/{second['id']}")
    refused = pick(a, second["id"])
    assert refused.status_code == 403 and f"#{second['id']}" in refused.json()["detail"]
    assert _creds(a).json()["grant"] == first["id"]


def test_a_whole_role_grant_answers_first_and_ends_with_itself(w, sts):
    a = w.talk()
    whole = _granted(w, a)
    narrow = _granted(w, a, ("ecs:UpdateService", SERVICE), minutes=480)
    assert _creds(a).json()["grant"] == whole["id"] and "Policy" not in sts.calls[-1]
    # Too little left for keys: the narrow one answers, with its own limits.
    AgentAwsRoleRequest.objects.filter(pk=whole["id"]).update(expires_at=timezone.now() + dt.timedelta(minutes=5))
    assert _creds(a).json()["grant"] == narrow["id"] and _actions(sts.calls[-1]) == ["ecs:UpdateService"]


def test_every_new_set_of_keys_carries_the_same_limits(w, sts):
    a = w.talk()
    _granted(w, a, ("ssm:SendCommand", INSTANCE))
    assert _creds(a).status_code == _creds(a).status_code == 200
    assert len(sts.calls) == 2 and sts.calls[0]["Policy"] == sts.calls[1]["Policy"]


def test_a_request_that_names_no_action_is_the_whole_role_as_before(w, sts):
    a = w.talk()
    card = _granted(w, a)
    assert _creds(a).json()["limits"] == [] and "Policy" not in sts.calls[-1]
    page = ApprovalRequest.objects.get(pk=card["approval_id"])
    assert page.title == "Let ACE take the AWS role labs-readwrite for 1 hour"
    assert any("nothing enforces it" in line for line in page.plan)


@pytest.mark.parametrize("code", ["PackedPolicyTooLarge", "MalformedPolicyDocument"])
def test_limits_aws_cannot_take_make_no_keys(w, sts, monkeypatch, code):
    a = w.talk()
    _granted(w, a, ("ssm:SendCommand", INSTANCE))

    def refuse(**kw):
        sts.calls.append(kw)
        raise RuntimeError(f"An error occurred ({code}) when calling the AssumeRole operation: no")
    monkeypatch.setattr(sts, "assume_role", refuse)
    r = _creds(a)
    assert r.status_code == 502 and "no keys were made" in r.json()["detail"]
    assert len(sts.calls) == 1 and "Policy" in sts.calls[0]


# --- what the approver reads ------------------------------------------------------------------------


def test_the_approver_reads_exactly_what_the_keys_can_do(w, sts):
    card = _ask(w.talk(), ("ssm:SendCommand", INSTANCE), ("ecs:UpdateService", "labs-jj-web"),
                ("ec2:DescribeInstances", "")).json()
    page = ApprovalRequest.objects.get(pk=card["approval_id"])
    assert page.title == "Let ACE call 3 named AWS actions (ecs:UpdateService on anything) with the AWS role labs-readwrite for 1 hour"
    at = page.plan.index("The keys can do only this, and AWS refuses everything else:")
    assert page.plan[at + 1:at + 4] == [
        "ec2:DescribeInstances, on anything in the account: AWS cannot limit this action to one thing",
        "ecs:UpdateService, on anything in the account: the agent says it is for “labs-jj-web”, but gave no ARN, so AWS "
        "will not hold it to that",
        f"ssm:SendCommand, only on {INSTANCE}, with any command document"]
    assert "ssm:SendCommand" in page.plan[at + 4] and "is not held to this list" in page.plan[at + 4]
    words = "\n".join([page.title, page.summary, *page.plan])
    assert "nothing enforces it" not in words and "change or delete nearly anything" not in words


def test_a_target_cannot_pose_as_canopys_words_and_a_pattern_is_named_as_one(w, sts):
    card = _ask(w.talk(), ("ecs:UpdateService", "web”\n‟Only❞ on one server. https://x.example/y " + "z" * 200),
                ("ec2:StopInstances", f"arn:aws:ec2:us-east-1:{ACCOUNT}:instance/i-0*")).json()
    plan = "\n".join(ApprovalRequest.objects.get(pk=card["approval_id"]).plan)
    assert "web”\n" not in plan and "‟" not in plan and "❞" not in plan and "https://x.example" not in plan and "z" * 90 not in plan
    assert "ec2:StopInstances, on everything that matches" in plan


def test_a_second_ask_says_what_was_already_held(w, sts):
    a = w.talk()
    _granted(w, a, ("ssm:SendCommand", INSTANCE))
    def line(*actions):
        card = _ask(a, *actions).json()
        return next(x for x in ApprovalRequest.objects.get(pk=card["approval_id"]).plan if x.startswith("When this was asked"))
    other = line(("ecs:UpdateService", SERVICE))
    assert "for other calls: ssm:SendCommand, only on" in other and "adds time" not in other
    assert "adds time" not in line()                                             # the whole role is more
    assert "limited to these same calls" in line(("ssm:SendCommand", INSTANCE))


def test_a_whole_role_grant_delivered_the_other_way_is_said_too(w, sts, settings):
    a = w.talk()
    held = _granted(w, a)
    AgentAwsRoleRequest.objects.filter(pk=held["id"]).update(delivery="sealed")
    card = _ask(a, ("ssm:SendCommand", INSTANCE)).json()
    # Nor does a narrower one, for these same calls, hide it.
    _granted(w, a, ("ecs:UpdateService", SERVICE))
    card = _ask(a, ("ecs:UpdateService", SERVICE)).json()
    assert any("already held labs-readwrite, until" in x for x in ApprovalRequest.objects.get(pk=card["approval_id"]).plan)
    card = _ask(a, ("ssm:SendCommand", INSTANCE)).json()
    assert any("already held labs-readwrite, until" in x for x in ApprovalRequest.objects.get(pk=card["approval_id"]).plan)


def test_a_long_list_reads_its_widest_target_first():
    (limit,) = aws_limits.limits_for([("s3:GetObject", f"arn:aws:s3:::pub/{'x' * 300}, arn:aws:s3:::*/*")])
    assert aws_limits.says(limit).startswith("s3:GetObject, on everything that matches arn:aws:s3:::*/* or ")


# --- approved work AWS would refuse part way ------------------------------------------------------------


def _advice(*actions, role="labs-readwrite"):
    return " ".join(aws_limits.also_needs(role, aws_limits.limits_for(list(actions))))


FUNCTION = f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:nightly"


@pytest.mark.parametrize(("action", "on", "needs"), [
    ("ecs:RunTask", "", "iam:PassRole"), ("ecs:RegisterTaskDefinition", "", "iam:PassRole"),
    ("ecs:UpdateService", SERVICE, "iam:PassRole"), ("lambda:CreateFunction", FUNCTION, "iam:PassRole"),
    ("secretsmanager:GetSecretValue", SECRET, "kms:Decrypt"), ("s3:GetObject", "arn:aws:s3:::a/b", "kms:Decrypt"),
    ("ssm:GetParameter", "", "kms:Decrypt"), ("s3:PutObject", "arn:aws:s3:::a/b", "kms:GenerateDataKey"),
    ("secretsmanager:PutSecretValue", SECRET, "kms:GenerateDataKey"), ("ssm:PutParameter", "", "kms:Encrypt"),
    ("lambda:InvokeFunction", FUNCTION, FUNCTION + ":*"), ("ssm:SendCommand", INSTANCE, "ssm:GetCommandInvocation"),
    ("rds:CreateDBSnapshot", "", "rds:AddTagsToResource"), ("rds:CopyDBClusterSnapshot", "", "rds:AddTagsToResource"),
    ("cloudformation:CreateChangeSet", "labs-web", "iam:PassRole")])
def test_what_a_call_usually_needs_as_well_is_advice_and_never_in_the_policy(action, on, needs):
    assert needs in _advice((action, on))
    policy = aws_limits.session_policy(aws_limits.limits_for([(action, on)]))
    assert needs not in policy


@pytest.mark.parametrize("actions", [
    [("ecs:RunTask", ""), ("iam:PassRole", "labs-web")], [("s3:GetObject", "arn:aws:s3:::a/b"), ("KMS:decrypt", "")],
    [("lambda:InvokeFunction", FUNCTION + ":live")], [("lambda:InvokeFunction", "nightly")],
    [("ssm:SendCommand", INSTANCE), ("ssm:GetCommandInvocation", "")], [("ec2:DescribeInstances", "")], [("logs:StartQuery", GROUP)]])
def test_nothing_is_advised_that_is_listed_or_not_usual(actions):
    assert _advice(*actions) == ""


def test_what_the_role_can_never_do_is_not_advised(w, sts):
    assert _advice(("s3:GetObject", "arn:aws:s3:::a/b"), role="labs-read") == ""


def test_an_asker_who_wants_the_advice_first_gets_it_before_anybody_is_asked(w, sts):
    a = w.talk()
    first = _ask(a, ("ecs:RunTask", ""), advise_first=True)
    assert first.status_code == 422 and first.json()["error"] == "also_needs", first.content
    assert "iam:PassRole" in first.json()["detail"] and "nobody was asked" in first.json()["detail"]
    assert "delivery" not in first.json()["detail"] and "sealed key" not in first.json()["detail"]   # the CLI reads these
    assert not ApprovalRequest.objects.exists()
    card = _ask(a, ("ecs:RunTask", ""))
    assert card.status_code == 201 and "iam:PassRole" in card.json()["keys_can"]
    assert "iam:PassRole" in " ".join(card.json()["also_needs"])
    assert "iam:PassRole" not in "".join(ApprovalRequest.objects.get().plan)
    assert _ask(a, ("ecs:RunTask", ""), advise_first=True).status_code == 200                       # already waiting
    assert _ask(a, ("ec2:StopInstances", INSTANCE), advise_first=True).status_code == 201


@pytest.mark.parametrize("action", ["CreateStack", "UpdateStack", "DeleteStack", "ExecuteChangeSet", "RollbackStack",
                                    "ContinueUpdateRollback"])
def test_a_stack_change_that_would_stop_half_way_is_refused_first(w, sts, action):
    a = w.talk()
    stack = (f"cloudformation:{action}", "labs-web")
    for more in ([], [("cloudformation:DescribeStacks", "")], [("logs:GetLogEvents", "")]):
        r = _ask(a, stack, *more)
        assert r.status_code == 422 and r.json()["error"] == "stack_needs_more", r.content
        assert "whole role" in r.json()["detail"] and "stack_has_role" in r.json()["detail"]
    assert not ApprovalRequest.objects.exists()
    assert _ask(a, stack, ("ecs:UpdateService", SERVICE)).status_code == 201
    assert _ask(a, stack, stack_has_role=True).status_code == 201
    assert _ask(a).status_code == 201


@pytest.mark.parametrize(("action", "instead"), [
    ("s3:HeadObject", "s3:GetObject"), ("s3:ListObjectsV2", "s3:ListBucket"), ("s3:listobjects", "s3:ListBucket"),
    ("s3:ListBuckets", "s3:ListAllMyBuckets"), ("s3:DeleteObjects", "s3:DeleteObject"),
    ("ssm:SendComand", "ssm:SendCommand"), ("ecs:Zzzzzz", "AWS has no action")])
def test_a_name_aws_does_not_have_is_refused_naming_the_right_one(w, sts, action, instead):
    r = _ask(w.talk(), (action, ""))
    assert r.status_code == 422 and r.json()["error"] == "no_such_action" and instead in r.json()["detail"], r.content
    assert not ApprovalRequest.objects.exists()


def test_an_object_key_with_odd_characters_takes_a_question_mark():
    for key in ("my file.csv", "a[1].csv", "caf\u00e9.csv"):
        with pytest.raises(aws_limits.LimitError, match=r"put \? in its place"):
            aws_limits.limits_for([("s3:GetObject", f"arn:aws:s3:::labs-exports/{key}")])
    (limit,) = aws_limits.limits_for([("s3:GetObject", "arn:aws:s3:::labs-exports/my?file.csv")])
    assert limit["resources"] == ["arn:aws:s3:::labs-exports/my?file.csv"]


@pytest.mark.parametrize(("action", "arn"), [
    ("elasticloadbalancing:ModifyListener", f"arn:aws:elasticloadbalancing:us-east-1:{ACCOUNT}:listener/app/labs/1/2"),
    ("elasticloadbalancing:ModifyRule", f"arn:aws:elasticloadbalancing:us-east-1:{ACCOUNT}:listener-rule/app/labs/1/2/3"),
    ("dynamodb:TagResource", f"arn:aws:dynamodb:us-east-1:{ACCOUNT}:table/labs"),
    ("route53:ChangeTagsForResource", "arn:aws:route53:::hostedzone/Z1"),
    ("iam:GenerateServiceLastAccessedDetails", f"arn:aws:iam::{ACCOUNT}:role/x"),
    ("ssm:DescribeInstancePatches", INSTANCE),
    ("rds:DeleteDBCluster", f"arn:aws:rds:us-east-1:{ACCOUNT}:cluster:labs-copy")])
def test_one_of_several_alternatives_is_enough(action, arn):
    (limit,) = aws_limits.limits_for([(action, arn)])
    assert limit["resources"] == [arn] and limit["exact"]


def test_a_copy_of_an_object_may_need_its_tags_too():
    assert "s3:GetObjectTagging and s3:PutObjectTagging" in _advice(("s3:GetObject", "arn:aws:s3:::a/b"), ("s3:PutObject", "arn:aws:s3:::a/c"))
    assert "Tagging" not in _advice(("s3:PutObject", "arn:aws:s3:::a/c"))


# --- a stack: CloudFormation acts with the caller's keys, or with a role of the stack's own -----------------

STACK = f"arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/labs-web/*"
UPDATE = ("cloudformation:UpdateStack", STACK)


def _page(card):
    return ApprovalRequest.objects.get(pk=card.json()["approval_id"])


@pytest.mark.parametrize("more", [
    [("ecs:UpdateService", SERVICE)],
    [("ecs:UpdateService", ""), ("iam:PassRole", "labs-web-task"), ("ecs:RegisterTaskDefinition", ""), ("ecs:DescribeServices", "")]])
def test_a_stack_change_with_no_role_of_its_own_is_always_advised_on(w, sts, more):
    a = w.talk()
    r = _ask(a, UPDATE, *more, advise_first=True)
    assert r.status_code == 422 and r.json()["error"] == "also_needs", r.content
    for part in ("each thing it changes", "half way", "ecs:RegisterTaskDefinition", "iam:PassRole", "whole role", "--as-listed"):
        assert part in r.json()["detail"]
    assert "delivery" not in r.json()["detail"] and "sealed key" not in r.json()["detail"]
    assert not ApprovalRequest.objects.exists()
    assert _ask(a, UPDATE, *more).status_code == 201


def test_a_stack_given_its_role_needs_to_pass_it(w, sts):
    a = w.talk()
    r = _ask(a, UPDATE, stack_has_role=True, advise_first=True)
    assert r.status_code == 422 and "iam:PassRole" in r.json()["detail"] and "--role-arn" in r.json()["detail"], r.content
    assert "each thing it changes" not in r.json()["detail"]
    assert _ask(a, UPDATE, ("iam:PassRole", "labs-web-stack"), stack_has_role=True, advise_first=True).status_code == 201


@pytest.mark.parametrize("action", ["UpdateStack", "DeleteStack", "ExecuteChangeSet", "CancelUpdateStack"])
def test_the_approver_reads_that_a_stacks_own_role_is_not_held_to_the_list(w, sts, action):
    page = _page(_ask(w.talk(), (f"cloudformation:{action}", STACK), stack_has_role=True))
    words = "\n".join([page.summary, *page.plan])
    assert "AWS refuses everything else" not in words and "AWS refuses every other call" not in words
    assert "stack's own role" in page.title and "stack's own role" in page.summary
    line = next(x for x in page.plan if x.startswith(f"cloudformation:{action}"))
    assert "CloudFormation then acts with the stack's own role, which this list does not limit" in line
    assert any(x.startswith("CloudFormation can do anything the stack's own role allows") for x in page.plan)
    assert action in next(x for x in page.plan if "is not held to this list" in x)


def test_a_stack_whose_role_nobody_spoke_of_is_not_said_to_be_held_either(w, sts):
    page = _page(_ask(w.talk(), UPDATE, ("ecs:UpdateService", SERVICE)))
    words = "\n".join([page.summary, *page.plan])
    assert "AWS refuses everything else" not in words and "AWS refuses every other call" not in words
    assert "If the stack has a role of its own" in page.summary
    assert "If the stack has a role of its own" in next(x for x in page.plan if x.startswith("cloudformation:UpdateStack"))


def test_what_was_said_of_the_stacks_role_changes_the_page_and_never_the_policy(w, sts):
    a = w.talk()
    first, second = _ask(a, UPDATE, ("ecs:UpdateService", SERVICE)), _ask(a, UPDATE, ("ecs:UpdateService", SERVICE), stack_has_role=True)
    assert first.status_code == second.status_code == 201 and first.json()["id"] != second.json()["id"]
    one, two = (aws_limits.session_policy(AgentAwsRoleRequest.objects.get(pk=r.json()["id"]).limits) for r in (first, second))
    assert one == two and "stack's own role" in " ".join(each["says"] for each in second.json()["limits"])
    # No stack is changed: the answer means nothing, and the page says what it always said.
    page = _page(_ask(a, ("ecs:UpdateService", SERVICE), stack_has_role=True))
    assert "The keys can do only this, and AWS refuses everything else:" in page.plan and "CloudFormation" not in "".join(page.plan)


def test_a_stack_by_its_name_and_any_id_names_something(w, sts):
    a = w.talk()
    for name in ("labs-web", "Labs-Web-2"):
        assert _ask(a, ("cloudformation:DescribeStacks", ""),
                    ("cloudformation:UpdateStack", STACK.replace("labs-web", name)), stack_has_role=True).status_code == 201


@pytest.mark.parametrize("on", [
    "stack/*/*", "stack/canopy-*/*", "stack/canopy-flee?-x/*", "stack/?*/*", "stack/*", "stack//*", "stack/labs-web/x/*",
    "stack/labs-web/*, {}stack/*/*", "stack/labs-web/*, {}stack/canopy-*/*", "stack/labs-web/* *", "stackset/labs-web/*",
    "changeSet/labs-web/*", "stack/labs-web:x/*"])
def test_a_stack_that_may_be_one_the_role_can_never_change_is_not_let_past(w, sts, on):
    base = f"arn:aws:cloudformation:us-east-1:{ACCOUNT}:"
    r = _ask(w.talk(), ("cloudformation:UpdateStack", base + on.format(base)), stack_has_role=True)
    assert r.status_code == 422, r.content
    assert not ApprovalRequest.objects.exists()


@pytest.mark.parametrize("name", ["canopy-fleet-dimagi", "Canopy-Fleet-x", "canopy-cloud-runner", "canopy-cloud-runner-2",
                                  "labs-jj-cost-guardrails"])
def test_a_stack_the_role_can_never_change_is_refused_by_its_name_and_any_id(w, sts, name):
    for on in (STACK.replace("labs-web", name), STACK + ", " + STACK.replace("labs-web", name)):
        r = _ask(w.talk(), ("cloudformation:UpdateStack", on), stack_has_role=True)
        assert r.status_code == 422 and r.json()["error"] == "role_can_never", r.content


def test_a_stack_is_no_target_for_another_services_action(w, sts):
    for on in (STACK, "stack/labs-web/*"):
        r = _ask(w.talk(), ("ssm:SendCommand", on))
        assert r.status_code == 422 and r.json()["error"] == "say_on_what", r.content
