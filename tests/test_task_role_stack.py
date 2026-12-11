"""canopy-web's own task role (deploy/aws/canopy-web-task-role.cfn.yaml) and the
stacks that attach to it. Checked on the templates, because none of this is
deployed by the pipeline — a hand-edit is the only way it changes."""
from __future__ import annotations

import importlib.util
import json

from tests.fixtures.cfn import AWS
from tests.fixtures.cfn import load_template as _load

ROLE = "canopy-web-task-role"


def _statements(role_props: dict) -> dict:
    return {s["Sid"]: s for p in role_props["Policies"] for s in p["PolicyDocument"]["Statement"]}


def test_the_role_is_named_and_only_ecs_tasks_in_this_account_assume_it():
    t = _load("canopy-web-task-role.cfn.yaml")
    assert t["Parameters"]["RoleName"]["Default"] == ROLE
    props = t["Resources"]["TaskRole"]["Properties"]
    assert props["RoleName"] == {"Ref": "RoleName"}
    (trust,) = props["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
    assert trust["Condition"]["StringEquals"]["aws:SourceAccount"] == {"Ref": "AWS::AccountId"}


def test_the_role_carries_ecs_exec_attachments_and_embedding_models_only():
    t = _load("canopy-web-task-role.cfn.yaml")
    st = _statements(t["Resources"]["TaskRole"]["Properties"])
    assert set(st) == {"EcsExec", "AttachmentsObjects", "EmbeddingModels", "EmbeddingRetentionCheck",
                       "VendLabsObserve"}
    # apps/agents/api_aws.py: labs-read only, never sts:AssumeRole on '*'. The write roles
    # (labs-readwrite, labs-config) are never assumed by canopy-web: they reach an agent sealed.
    assert st["VendLabsObserve"]["Resource"] == {
        "Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/labs-jj-observe-readonly"}
    assert "labs-jj-agent-" not in json.dumps(st)
    assert st["EmbeddingRetentionCheck"]["Action"] == "bedrock:GetModelInvocationLoggingConfiguration"
    assert all(a.startswith("ssmmessages:") for a in st["EcsExec"]["Action"])
    assert set(st["AttachmentsObjects"]["Action"]) == {"s3:PutObject", "s3:GetObject", "s3:DeleteObject"}
    # Memory search: invoke embedding models only — never a generating model.
    assert st["EmbeddingModels"]["Action"] == "bedrock:InvokeModel"
    arns = [r["Sub"] for r in st["EmbeddingModels"]["Resource"]]
    assert arns and all("foundation-model/cohere.embed-" in a or "foundation-model/amazon.titan-embed-" in a
                        for a in arns)


def test_attachments_bucket_is_the_one_canopy_web_writes():
    role = _load("canopy-web-task-role.cfn.yaml")
    web = _load("canopy-web.cfn.yaml")
    bucket = web["Resources"]["AttachmentsBucket"]["Properties"]["BucketName"]
    assert role["Parameters"]["AttachmentsBucketName"]["Default"] == bucket
    # `"Name" in e` skips a conditional (`!If`) entry such as VAULT_KMS_KEY_ID.
    env = {e["Name"]: e["Value"] for e in
           web["Resources"]["TaskDefinition"]["Properties"]["ContainerDefinitions"][0]["Environment"]
           if "Name" in e}
    assert env["CANOPY_ATTACHMENTS_BUCKET"] == bucket


def test_ses_and_mail_policies_can_attach_to_both_roles_during_the_cutover():
    # A list, so the grants can sit on the shared role AND canopy-web-task-role
    # while the task moves; a String would force a gap in mail.
    email = _load("canopy-email.cfn.yaml")
    assert email["Parameters"]["TaskRoleName"]["Type"] == "CommaDelimitedList"
    assert email["Resources"]["SendEmailPolicy"]["Properties"]["Roles"] == {"Ref": "TaskRoleName"}
    mail = _load("canopy-mail.cfn.yaml")
    assert mail["Parameters"]["TaskRoleName"]["Type"] == "CommaDelimitedList"
    assert mail["Resources"]["MailPolicy"]["Properties"]["Roles"] == {"Ref": "TaskRoleName"}


def test_the_canopy_web_deploy_role_may_pass_the_new_role():
    spec = importlib.util.spec_from_file_location("deploy_roles", AWS / "deploy_roles.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # no side effects: main() runs only as a script
    pol = mod.policy_for("canopy-web", mod.APPS["canopy-web"])
    passable = [r for s in pol["Statement"] if s["Action"] == "iam:PassRole" for r in s["Resource"]]
    assert f"arn:aws:iam::{mod.ACCT}:role/{ROLE}" in passable
    # ...and NOT the shared task role: a pipeline that could pass it could move canopy-web back onto it.
    assert f"arn:aws:iam::{mod.ACCT}:role/labs-jj-ecs-task-role" not in passable
    assert f"arn:aws:iam::{mod.ACCT}:role/labs-jj-ecs-task-execution-role" in passable
    # The other apps still run as the shared task role and must keep passing it.
    for app in ("ace-web", "connect-labs"):
        other = mod.policy_for(app, mod.APPS[app])
        other_pass = [r for s in other["Statement"] if s["Action"] == "iam:PassRole" for r in s["Resource"]]
        assert f"arn:aws:iam::{mod.ACCT}:role/labs-jj-ecs-task-role" in other_pass, app
    # No other app may pass canopy-web's role.
    for app in ("ace-web", "connect-labs"):
        other = mod.policy_for(app, mod.APPS[app])
        assert ROLE not in str(other), app


def test_the_canopy_web_deploy_role_may_log_in_to_public_ecr():
    # deploy-labs.yml logs in to public ECR so the Dockerfile's public.ecr.aws
    # base images pull authenticated (anonymous pulls hit 429 Data limit
    # exceeded). The login needs both actions; neither takes a resource.
    spec = importlib.util.spec_from_file_location("deploy_roles", AWS / "deploy_roles.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    pol = mod.policy_for("canopy-web", mod.APPS["canopy-web"])
    stmt = {s["Sid"]: s for s in pol["Statement"]}["PublicEcrLoginTakesNoResource"]
    assert set(stmt["Action"]) == {"ecr-public:GetAuthorizationToken", "sts:GetServiceBearerToken"}
    assert stmt["Resource"] == "*"
    # Read-only login: nothing that could push to a public repository.
    assert not any(a.startswith("ecr-public:") and a != "ecr-public:GetAuthorizationToken"
                   for s in pol["Statement"] for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"]))
    workflow = (AWS.parent.parent / ".github/workflows/deploy-labs.yml").read_text()
    assert "registry-type: public" in workflow


def test_the_canopy_web_deploy_role_may_upload_runner_releases_and_nothing_more():
    # The runner-installer workflow (main only, this same OIDC role) uploads the
    # built bundles under runner-releases/ in the attachments bucket. Write-only,
    # that prefix only: it cannot read or delete chat attachments.
    spec = importlib.util.spec_from_file_location("deploy_roles", AWS / "deploy_roles.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    pol = mod.policy_for("canopy-web", mod.APPS["canopy-web"])
    stmt = {s["Sid"]: s for s in pol["Statement"]}["UploadRunnerReleasesOnly"]
    assert stmt["Action"] == "s3:PutObject"
    assert stmt["Resource"] == (
        "arn:aws:s3:::labs-jj-canopy-web-attachments-858923557655/runner-releases/*")
    s3 = [s for s in pol["Statement"]
          if any(a.startswith("s3:") for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"]))]
    assert sorted(s["Sid"] for s in s3) == ["DriftReadsOwnResources", "UploadRunnerReleasesOnly"]
    # Drift detection reads the bucket's own settings, on the bucket ARN: no object.
    drift = next(s for s in s3 if s["Sid"] == "DriftReadsOwnResources")
    assert all(a.startswith(("s3:GetBucket", "s3:Get", "s3:ListTagsForResource"))
               for a in drift["Action"] if a.startswith("s3:"))
    assert not {"s3:GetObject", "s3:DeleteObject", "s3:ListBucket"} & set(drift["Action"])
    assert [r for r in drift["Resource"] if r.startswith("arn:aws:s3:")] == [
        "arn:aws:s3:::labs-jj-canopy-web-attachments-858923557655"]
    for app in ("ace-web", "connect-labs"):
        assert "runner-releases" not in str(mod.policy_for(app, mod.APPS[app])), app


def test_the_connections_key_is_granted_by_its_key_policy_not_by_the_role():
    """canopy-web's connection key names the task role in ITS policy (canopy-web-connections-key.cfn.yaml);
    the role stack grants no kms, and the app stack's CONNECTIONS_SERVER_KMS_KEY is an empty-by-default parameter."""
    st = _statements(_load("canopy-web-task-role.cfn.yaml")["Resources"]["TaskRole"]["Properties"])
    assert not any(str(a).startswith("kms:") for s in st.values() for a in
                   ([s["Action"]] if isinstance(s["Action"], str) else s["Action"]))
    app = _load("canopy-web.cfn.yaml")
    assert app["Parameters"]["ConnectionsServerKmsKey"]["Default"] == ""
    env = app["Resources"]["TaskDefinition"]["Properties"]["ContainerDefinitions"][0]["Environment"]
    assert {"Name": "CONNECTIONS_SERVER_KMS_KEY", "Value": {"Ref": "ConnectionsServerKmsKey"}} in env
    assert app["Parameters"]["ConnectionsServerStatements"]["Default"] == "false"
    assert {"Name": "CONNECTIONS_SERVER_STATEMENTS", "Value": {"Ref": "ConnectionsServerStatements"}} in env


def test_the_rsa_connections_keys_sit_beside_the_p256_key_and_are_off_by_default():
    """Connections v3 (apps/connections/server_key_rsa.py): an RSA_4096 ENCRYPT_DECRYPT key canopy-web may
    only Decrypt with and an RSA_4096 SIGN_VERIFY key it may only Sign with, in the same stack as the
    P-256 key, which is unchanged; the app stack passes both as empty-by-default parameters."""
    t = _load("canopy-web-connections-key.cfn.yaml")
    res = t["Resources"]
    assert (res["ConnectionsKey"]["Properties"]["KeySpec"], res["ConnectionsKey"]["Properties"]["KeyUsage"]) == (
        "ECC_NIST_P256", "KEY_AGREEMENT")
    for name, usage, actions in (("RsaKey", "ENCRYPT_DECRYPT", ["kms:Decrypt", "kms:GetPublicKey"]),
                                 ("RsaSignKey", "SIGN_VERIFY", ["kms:Sign", "kms:GetPublicKey"])):
        props = res[name]["Properties"]
        assert (props["KeySpec"], props["KeyUsage"]) == ("RSA_4096", usage)
        assert res[name]["DeletionPolicy"] == "Retain"
        task = [s for s in props["KeyPolicy"]["Statement"] if s["Principal"] == {"AWS": {"Ref": "TaskRoleArn"}}]
        assert [s["Action"] for s in task] == [actions]
    assert {"RsaKeyAlias", "RsaSignKeyAlias", "KeyAlias"} <= set(t["Outputs"])
    app = _load("canopy-web.cfn.yaml")
    env = app["Resources"]["TaskDefinition"]["Properties"]["ContainerDefinitions"][0]["Environment"]
    for param, var in (("ConnectionsServerRsaKmsKey", "CONNECTIONS_SERVER_RSA_KMS_KEY"),
                       ("ConnectionsServerRsaSignKmsKey", "CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY")):
        assert app["Parameters"][param]["Default"] == ""
        assert {"Name": var, "Value": {"Ref": param}} in env
