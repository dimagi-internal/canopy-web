"""Generate one scoped GitHub Actions deploy role per deployment.

Run it to print/emit the policies (to /tmp/role-<app>-{policy,trust}.json);
apply the permissions with `aws iam put-role-policy` and a TRUST change with

    aws iam update-assume-role-policy --role-name github-actions-<app>-deploy \
        --policy-document file:///tmp/role-<app>-trust.json

Nothing applies this file automatically — an edit here is not live until a
human runs those commands. This
file exists because the alternative is what was here before: the deploy role's
grants were hand-made on a shared role and tracked nowhere, so nobody could
review them and adding a resource type meant a failed deploy for whoever
deployed next (a new `AWS::SecretsManager::Secret` in canopy-web's template
blocked ALL three deployments).

Before this, ONE role (`github-actions-labs-deploy`) was assumable by six OIDC
subjects — including two personal-account repos — and held the union of every
deployment's permissions. connect-labs' CI could modify canopy-web's stack and
delete its secrets. Now each deployment has a role trusting exactly one repo
and scoped to its own stack, secrets, ECR repo, target group and log groups.

Shared infra stays shared on purpose (one ALB, one RDS, one ECS cluster, the
two task roles) — that is a cost decision, not an accident.

**The TASK EXECUTION role is the other half, and was the bigger hole.**
`labs-jj-ecs-task-execution-role` is shared by every container in every app and
had the AWS-managed `SecretsManagerReadWrite` attached: `secretsmanager:*` on
`*`, so any container's startup role could read, overwrite or DELETE every
secret in the account — plus `lambda:CreateFunction`, `s3:GetObject` and
`cloudformation:CreateChangeSet`, none of which a task-startup role has any use
for. Someone had carefully scoped the inline policy to `labs-jj-*`; the managed
policy made that scoping decorative.

The managed policy is detached. Reads are granted only by scoped inline policies:
`labs-jj-*` (SecretsManagerAccess, pre-existing), the three umami ARNs, and
`canopy-web/*` + `ace-web/*` + `labs/*` (AppPrefixedSecretsRead, added first so
there was never a window where a container could not read). Those four prefixes
are exactly what the live task definitions reference — enumerated from ECS, not
guessed. No secret uses a customer-managed KMS key, so nothing needed
`kms:Decrypt`.

Renaming the 34 unprefixed secrets was considered and is NOT the fix. Secrets
Manager has no rename API (it is create + repoint every task definition +
delete), the 34 span FOUR apps rather than one, and neither ace-web nor
connect-labs declares secrets in CloudFormation at all — they reference
pre-existing ARNs — so no deploy role needs a secrets grant for them. The
isolation people expect from prefixes was really being defeated by the shared
execution role, which is now scoped.


Built by NARROWING the existing shared policies rather than authoring from
scratch: omission is the dangerous failure (a missing permission breaks a
deploy), so every statement below traces to one that exists today. Only the
resources change.

`*` is kept exactly where the existing policies keep it, for the reason their
own Sids record: the action does not support resource-level permissions, or
(for creates) the resource has no ARN yet when the preflight simulates.
"""
import json

ACCT = "858923557655"
REGION = "us-east-1"
ECS_CLUSTER = "labs-jj-cluster"

APPS = {
    "canopy-web": {
        # canopy-web was transferred into the org, so GitHub mints the IMMUTABLE
        # subject. The name-based form silently fails AssumeRoleWithWebIdentity.
        #
        # MAIN ONLY, not `:*`. Both workflows that assume this role run from
        # main and nowhere else: deploy-labs.yml refuses any other ref in its
        # `guard` job, and infra-drift.yml runs on a schedule (default branch)
        # plus a dispatch that now refuses a branch too. With `:*` any branch
        # of this repo — a dispatch from an unmerged PR branch — could mint
        # this role and push an image or change the stack; the in-workflow
        # guard was the only thing stopping it, and the workflow file on that
        # branch is exactly what such a branch controls. Neither workflow uses
        # a GitHub `environment:`, which would change the subject's shape to
        # `:environment:<name>` — adding one means updating this.
        "sub": "repo:dimagi-internal@272902307/canopy-web@1193139337:ref:refs/heads/main",
        "stack": "canopy-web",
        "secret_prefix": "canopy-web/",
        "ecr": ["labs-jj-canopy-web"],
        "target_group": "labs-jj-canopy-web-tg",
        "log_groups": ["/ecs/labs-jj-canopy-web"],
        # canopy-web.cfn.yaml: ServiceName + TaskDefinition Family.
        "ecs_services": ["labs-jj-canopy-web"],
        "task_families": ["labs-jj-canopy-web"],
        # The service's count is Application Auto Scaling's (canopy-web.cfn.yaml
        # `ScalableTarget` + `CpuScalingPolicy`): CloudFormation registers the target and
        # puts the target-tracking policy, whose CloudWatch alarms it creates and deletes.
        "autoscaling": True,
        "preflight": True,
        "metrics": True,
        # canopy-web's OWN task role (canopy-web-task-role.cfn.yaml). The deploy
        # passes it to ECS twice — CloudFormation registering the task definition
        # and the migrate step registering a copy of the live one — so without
        # this the first pipeline deploy after the cutover fails on iam:PassRole.
        "task_roles": ["canopy-web-task-role"],
        # deploy-labs.yml logs in to PUBLIC ECR before buildx so the Dockerfile's
        # `FROM public.ecr.aws/...` base images pull authenticated. Anonymous
        # pulls share a per-IP data quota with every other GitHub runner and
        # failed the build with `429 toomanyrequests: Data limit exceeded`.
        "public_ecr_login": True,
        # Runner installers (.github/workflows build the macOS/Windows bundles on
        # main and upload them, manifest.json last). The bucket is the
        # attachments bucket; only this prefix, and only PutObject: the workflow
        # writes new objects and never reads, lists or deletes. canopy-web's own
        # task role reads them (the bucket policy's GetObject) to presign
        # downloads.
        "runner_releases": "labs-jj-canopy-web-attachments-858923557655/runner-releases/",
        # The cloud runner's first-boot seed (runner/ec2/publish_seed.sh), which every
        # deploy now publishes: only up.sh did, and it fell 300 commits behind main, so a
        # new fleet member booted 12-day-old code. Write-only, its names only: never
        # GetSecretValue, never another canopy/cloud-runner/* secret.
        "runner_seed": "canopy/cloud-runner/runner-seed",
        # The stack's own buckets, which drift detection reads (`DriftReadsOwnResources`).
        "drift_buckets": ["labs-jj-canopy-web-attachments-858923557655"],
    },
    "ace-web": {
        # main only: every ace-web workflow that assumes this role runs from
        # main, and none uses an `environment:` (which would change the
        # subject to `:environment:<name>`). A pushed branch cannot deploy.
        "sub": "repo:dimagi-internal/ace-web:ref:refs/heads/main",
        "stack": "ace-web",
        "secret_prefix": "ace-web/",
        "ecr": ["labs-jj-ace-web", "labs-jj-ace-web-frontend"],
        "target_group": "labs-jj-ace-web-tg",
        "log_groups": ["/ecs/labs-jj-ace-web"],
        # Its CFN stack rolls this service; the deploy's migrate and the
        # backfill/sync workflows run this family. Nothing else (CloudTrail).
        "ecs_services": ["labs-jj-ace-web"],
        "task_families": ["labs-jj-ace-web"],
        "preflight": False,
        "metrics": False,
    },
    "connect-labs": {
        # main only. Pull request CI builds its image on GHCR with no AWS role
        # (ci.yml build-image); the deploy copies it into ECR after checking its
        # provenance. A PR runs its own workflow file, so it must hold no role.
        "sub": "repo:dimagi-internal/connect-labs:ref:refs/heads/main",
        # No CloudFormation stack: connect-labs updates ECS directly.
        "stack": None,
        # Its 34 secrets have NO prefix, so there is nothing to scope to. Left
        # out entirely rather than granted on "*": its deploy does not create
        # secrets, so it needs none. See the note in the PR.
        "secret_prefix": None,
        "ecr": ["labs-jj-commcare-connect"],
        "target_group": None,
        "log_groups": ["/ecs/labs-jj-web", "/ecs/labs-jj-worker"],
        # deploy-labs.yml rolls both services and runs migrate as the web
        # family; run-labs-command.yml runs the web family. Nothing else.
        "ecs_services": ["labs-jj-web", "labs-jj-worker"],
        "task_families": ["labs-jj-web", "labs-jj-worker"],
        "preflight": False,
        "metrics": True,
    },
}


def policy_for(app: str, cfg: dict) -> dict:
    st = []

    if cfg["stack"]:
        st.append({
            "Sid": "OwnStackChangeSetsOnly",
            "Effect": "Allow",
            "Action": [
                "cloudformation:CreateChangeSet", "cloudformation:DescribeChangeSet",
                "cloudformation:ExecuteChangeSet", "cloudformation:DeleteChangeSet",
                "cloudformation:ListChangeSets", "cloudformation:DescribeStacks",
                "cloudformation:DescribeStackEvents", "cloudformation:DescribeStackResource",
                "cloudformation:DescribeStackResources", "cloudformation:GetTemplate",
                "cloudformation:UpdateStack", "cloudformation:CreateStack",
                # Detecting a stack's drift detects each resource's, which is its own action:
                # without it DetectStackDrift is AccessDenied (the daily drift check).
                "cloudformation:DetectStackDrift", "cloudformation:DetectStackResourceDrift",
                "cloudformation:DescribeStackResourceDrifts",
                "cloudformation:CreateUploadBucket",
            ],
            "Resource": [
                f"arn:aws:cloudformation:{REGION}:{ACCT}:stack/{cfg['stack']}/*",
                # A change-set ARN carries no stack, so it cannot be scoped to one.
                f"arn:aws:cloudformation:{REGION}:{ACCT}:changeSet/*/*",
            ],
        })
        st.append({
            "Sid": "CfnCallsThatTakeNoResource",
            "Effect": "Allow",
            "Action": [
                "cloudformation:GetTemplateSummary",
                "cloudformation:DescribeStackDriftDetectionStatus",
            ],
            "Resource": "*",
        })

    st.append({
        "Sid": "OwnEcrReposOnly",
        "Effect": "Allow",
        "Action": [
            "ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer",
            "ecr:BatchGetImage", "ecr:PutImage", "ecr:InitiateLayerUpload",
            "ecr:UploadLayerPart", "ecr:CompleteLayerUpload",
            "ecr:DescribeImages", "ecr:ListImages",
        ],
        "Resource": [f"arn:aws:ecr:{REGION}:{ACCT}:repository/{r}" for r in cfg["ecr"]],
    })
    st.append({
        "Sid": "EcrLoginTakesNoResource",
        "Effect": "Allow",
        "Action": "ecr:GetAuthorizationToken",
        "Resource": "*",
    })

    if cfg.get("public_ecr_login"):
        # Public ECR login (`amazon-ecr-login` with registry-type: public) calls
        # ecr-public:GetAuthorizationToken, which needs sts:GetServiceBearerToken
        # alongside it. Neither supports resource-level permissions. The token
        # only authenticates PULLS of public images — this grants no push to
        # any public repository.
        st.append({
            "Sid": "PublicEcrLoginTakesNoResource",
            "Effect": "Allow",
            "Action": ["ecr-public:GetAuthorizationToken", "sts:GetServiceBearerToken"],
            "Resource": "*",
        })

    if cfg.get("ecs_services"):
        # Scoped: this deployment may roll ITS service and run ITS task family,
        # and nothing else on the shared cluster. With these on "*" (below, and
        # what the apps had before), one app's deploy credentials
        # could UpdateService ace-web's or connect-labs' service, or RunTask any
        # task definition in the account with the shared task roles — i.e. a
        # bad workflow on canopy-web reached every labs app. Agents ship to
        # main without a human review, so "it had to merge first" is not the
        # boundary; what the role can touch is.
        #
        # Every call the pipeline makes is still covered (deploy-labs.yml):
        #   describe/register the migrate task def  → EcsCallsThatTakeNoResource
        #   run-task + describe-tasks + wait        → RunOwnTaskFamilyOnly / no-resource
        #   CFN rolling the service (UpdateService) → OwnServiceOnly
        #   the failure report's describe-services  → OwnServiceOnly
        # The migrate task def is registered from the LIVE one with only the
        # image swapped, so it is the same family. preflight.py simulates
        # UpdateService against the service's real ARN, so it sees this grant.
        cluster_arn = f"arn:aws:ecs:{REGION}:{ACCT}:cluster/{ECS_CLUSTER}"
        st.append({
            "Sid": "OwnServiceOnly",
            "Effect": "Allow",
            "Action": ["ecs:UpdateService", "ecs:DescribeServices"],
            # The long, cluster-qualified ARN — what `describe-services`
            # returns for this service.
            "Resource": [f"arn:aws:ecs:{REGION}:{ACCT}:service/{ECS_CLUSTER}/{s}"
                         for s in cfg["ecs_services"]],
        })
        st.append({
            "Sid": "RunOwnTaskFamilyOnly",
            "Effect": "Allow",
            "Action": "ecs:RunTask",
            "Resource": [f"arn:aws:ecs:{REGION}:{ACCT}:task-definition/{f}:*"
                         for f in cfg["task_families"]],
            "Condition": {"ArnEquals": {"ecs:cluster": cluster_arn}},
        })
        # Register/DescribeTaskDefinition take no resource. Registering alone
        # runs nothing (RunTask/UpdateService above are what would), and
        # DescribeTasks/ListTasks are reads.
        st.append({
            "Sid": "EcsCallsThatTakeNoResource",
            "Effect": "Allow",
            "Action": [
                "ecs:DescribeTaskDefinition", "ecs:RegisterTaskDefinition",
                "ecs:DescribeTasks", "ecs:ListTasks",
            ],
            "Resource": "*",
        })
    else:
        # Unscoped, as the shared policy had it: the describe/register calls do
        # not support resource-level permissions, and narrowing RunTask/
        # UpdateService needs this deployment's service and task family names,
        # which are not recorded here — a guess would be a broken deploy.
        st.append({
            "Sid": "EcsDeployActions",
            "Effect": "Allow",
            "Action": [
                "ecs:UpdateService", "ecs:DescribeServices", "ecs:DescribeTaskDefinition",
                "ecs:DescribeTasks", "ecs:ListTasks", "ecs:RunTask",
                "ecs:RegisterTaskDefinition",
            ],
            "Resource": "*",
        })
    # An app with its own task role(s) passes those instead of the shared task
    # role: canopy-web runs on canopy-web-task-role, so its
    # pipeline must not be able to put it back on the role every labs app shares.
    shared = [f"arn:aws:iam::{ACCT}:role/labs-jj-ecs-task-execution-role"]
    if not cfg.get("task_roles"):
        shared.append(f"arn:aws:iam::{ACCT}:role/labs-jj-ecs-task-role")
    st.append({
        "Sid": "PassSharedTaskRolesToEcs",
        "Effect": "Allow",
        "Action": "iam:PassRole",
        "Resource": shared,
    })
    if cfg.get("task_roles"):
        st.append({
            "Sid": "PassOwnTaskRoleToEcs",
            "Effect": "Allow",
            "Action": "iam:PassRole",
            "Resource": [f"arn:aws:iam::{ACCT}:role/{r}" for r in cfg["task_roles"]],
        })
    st.append({
        "Sid": "NetworkDescribesForRunTask",
        "Effect": "Allow",
        "Action": [
            "ec2:DescribeVpcs", "ec2:DescribeSubnets",
            "ec2:DescribeSecurityGroups", "ec2:DescribeNetworkInterfaces",
        ],
        "Resource": "*",
    })

    if cfg["target_group"]:
        st.append({
            "Sid": "OwnTargetGroupOnly",
            "Effect": "Allow",
            "Action": [
                "elasticloadbalancing:DescribeTargetGroupAttributes",
                "elasticloadbalancing:ModifyTargetGroup",
                "elasticloadbalancing:ModifyTargetGroupAttributes",
            ],
            "Resource": [
                f"arn:aws:elasticloadbalancing:{REGION}:{ACCT}:targetgroup/{cfg['target_group']}/*"
            ],
        })
        st.append({
            "Sid": "ElbDescribeTakesNoResource",
            "Effect": "Allow",
            "Action": "elasticloadbalancing:DescribeTargetGroups",
            "Resource": "*",
        })

    if cfg["secret_prefix"]:
        st.append({
            "Sid": "CreateTimeSecretActionsCannotBeScoped",
            "Effect": "Allow",
            "Action": [
                "secretsmanager:CreateSecret", "secretsmanager:TagResource",
                "secretsmanager:GetRandomPassword",
            ],
            "Resource": "*",
        })
        st.append({
            "Sid": "MutateOwnSecretsOnly",
            "Effect": "Allow",
            "Action": [
                "secretsmanager:DescribeSecret", "secretsmanager:UpdateSecret",
                "secretsmanager:PutSecretValue", "secretsmanager:DeleteSecret",
                "secretsmanager:RestoreSecret", "secretsmanager:UntagResource",
            ],
            "Resource": [
                f"arn:aws:secretsmanager:{REGION}:{ACCT}:secret:{cfg['secret_prefix']}*"
            ],
        })
        # Deliberately NOT GetSecretValue: the deploy role writes secrets, the
        # ECS task execution role reads them at runtime.

    if cfg.get("runner_releases"):
        st.append({
            "Sid": "UploadRunnerReleasesOnly",
            "Effect": "Allow",
            "Action": "s3:PutObject",
            "Resource": f"arn:aws:s3:::{cfg['runner_releases']}*",
        })

    if cfg.get("runner_seed"):
        # The manifest and its parts (`<seed>` and `<seed>-part-<n>`). CreateSecret is
        # already granted unscoped (`CreateTimeSecretActionsCannotBeScoped`).
        st.append({
            "Sid": "PublishRunnerSeedOnly",
            "Effect": "Allow",
            "Action": ["secretsmanager:DescribeSecret", "secretsmanager:PutSecretValue",
                       "secretsmanager:DeleteSecret"],
            "Resource": f"arn:aws:secretsmanager:{REGION}:{ACCT}:secret:{cfg['runner_seed']}*",
        })

    if cfg["log_groups"]:
        st.append({
            "Sid": "OwnLogGroupsOnly",
            "Effect": "Allow",
            "Action": ["logs:GetLogEvents", "logs:FilterLogEvents", "logs:DescribeLogStreams"],
            "Resource": [f"arn:aws:logs:{REGION}:{ACCT}:log-group:{g}:*" for g in cfg["log_groups"]],
        })
        # Hand-added to all three live roles before this file recorded it
        # (found by diffing live against generated); without it here,
        # re-applying the generated policy would silently drop it.
        st.append({
            "Sid": "DescribeLogGroupsTakesNoResource",
            "Effect": "Allow",
            "Action": "logs:DescribeLogGroups",
            "Resource": "*",
        })

    if cfg.get("drift_buckets"):
        # Drift detection (the daily Infra drift check) reads every property of every
        # resource in the stack AS THIS ROLE. A property the role cannot read comes
        # back null: the resource reads UNKNOWN, or as if its settings had been
        # removed (the attachments bucket's encryption and public-access block).
        # Read-only, on the stack's own resources.
        st.append({
            "Sid": "DriftReadsOwnResources",
            "Effect": "Allow",
            "Action": [
                "ecr:DescribeRepositories", "ecr:GetLifecyclePolicy", "ecr:GetRepositoryPolicy",
                "ecr:ListTagsForResource",
                "logs:ListTagsForResource", "logs:ListTagsLogGroup", "logs:DescribeIndexPolicies",
                "s3:GetBucketPublicAccessBlock", "s3:GetBucketOwnershipControls",
                "s3:GetEncryptionConfiguration", "s3:GetLifecycleConfiguration", "s3:GetBucketPolicy",
                "s3:GetBucketTagging", "s3:GetBucketVersioning", "s3:GetBucketCORS", "s3:GetBucketLogging",
                "s3:GetBucketNotification", "s3:GetBucketWebsite", "s3:GetBucketAcl",
                "s3:GetAccelerateConfiguration", "s3:GetReplicationConfiguration",
                "s3:GetBucketObjectLockConfiguration", "s3:GetIntelligentTieringConfiguration",
                "s3:GetAnalyticsConfiguration", "s3:GetInventoryConfiguration",
                "s3:GetMetricsConfiguration", "s3:GetBucketLocation", "s3:GetBucketAbac",
                "s3:GetBucketMetadataConfiguration", "s3:GetBucketMetadataTableConfiguration",
                "s3:ListTagsForResource",
            ],
            "Resource": ([f"arn:aws:ecr:{REGION}:{ACCT}:repository/{r}" for r in cfg["ecr"]]
                         + [f"arn:aws:logs:{REGION}:{ACCT}:log-group:{g}" for g in cfg["log_groups"]]
                         + [f"arn:aws:logs:{REGION}:{ACCT}:log-group:{g}:*" for g in cfg["log_groups"]]
                         + [f"arn:aws:s3:::{b}" for b in cfg["drift_buckets"]]),
        })
        st.append({
            "Sid": "DriftElbReadsTakeNoResource",
            "Effect": "Allow",
            "Action": ["elasticloadbalancing:DescribeRules", "elasticloadbalancing:DescribeListeners",
                       "elasticloadbalancing:DescribeTags", "elasticloadbalancing:DescribeTargetGroupAttributes",
                       "elasticloadbalancing:DescribeTargetHealth"],
            "Resource": "*",
        })

    if cfg.get("autoscaling"):
        # Application Auto Scaling has no ARN for a target before it is registered, and its
        # scalable-target ARNs are opaque ids, so the calls are granted on "*" (a condition
        # key would also read as denied in preflight.py's simulate, which passes none).
        # Scaling acts through the ECS service-linked role, never this one.
        st.append({
            "Sid": "OwnServiceAutoscaling",
            "Effect": "Allow",
            "Action": [
                "application-autoscaling:RegisterScalableTarget",
                "application-autoscaling:DeregisterScalableTarget",
                "application-autoscaling:DescribeScalableTargets",
                "application-autoscaling:PutScalingPolicy",
                "application-autoscaling:DeleteScalingPolicy",
                "application-autoscaling:DescribeScalingPolicies",
                "application-autoscaling:DescribeScalingActivities",
                # Read by nightly drift detection (infra-drift.yml), as the caller.
                "application-autoscaling:DescribeScheduledActions",
                "application-autoscaling:TagResource",
            ],
            "Resource": "*",
        })
        # The target-tracking alarms Application Auto Scaling names after the service.
        st.append({
            "Sid": "OwnServiceAutoscalingAlarms",
            "Effect": "Allow",
            "Action": ["cloudwatch:PutMetricAlarm", "cloudwatch:DeleteAlarms"],
            "Resource": [f"arn:aws:cloudwatch:{REGION}:{ACCT}:alarm:TargetTracking-service/{ECS_CLUSTER}/{s}-*"
                         for s in cfg["ecs_services"]],
        })
        st.append({
            "Sid": "DescribeAlarmsTakesNoResource",
            "Effect": "Allow",
            "Action": "cloudwatch:DescribeAlarms",
            "Resource": "*",
        })

    if cfg["metrics"]:
        st.append({
            "Sid": "DeployMetricTakesNoResource",
            "Effect": "Allow",
            "Action": "cloudwatch:PutMetricData",
            "Resource": "*",
        })

    if cfg["preflight"]:
        st.append({
            "Sid": "PreflightSelfCheckTakesNoResource",
            "Effect": "Allow",
            "Action": "iam:SimulatePrincipalPolicy",
            "Resource": "*",
        })

    return {"Version": "2012-10-17", "Statement": st}


def _subs(cfg: dict) -> list[str]:
    """The OIDC subjects a role trusts: one string or a list, always one repo."""
    return [cfg["sub"]] if isinstance(cfg["sub"], str) else list(cfg["sub"])


def trust_for(cfg: dict) -> dict:
    return {
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Federated": f"arn:aws:iam::{ACCT}:oidc-provider/token.actions.githubusercontent.com"},
            "Action": "sts:AssumeRoleWithWebIdentity",
            "Condition": {
                "StringEquals": {"token.actions.githubusercontent.com:aud": "sts.amazonaws.com"},
                # ONE repo. This is the whole point.
                "StringLike": {"token.actions.githubusercontent.com:sub": _subs(cfg)},
            },
        }],
    }


def main() -> None:
    for app, cfg in APPS.items():
        pol = policy_for(app, cfg)
        json.dump(pol, open(f"/tmp/role-{app}-policy.json", "w"), indent=2)
        json.dump(trust_for(cfg), open(f"/tmp/role-{app}-trust.json", "w"), indent=2)
        n_star = sum(1 for s in pol["Statement"] if s["Resource"] == "*")
        print(f"{app:14} {len(pol['Statement']):2} statements  ({n_star} on * — all documented)  "
              f"sub={', '.join(_subs(cfg))[:90]}")


if __name__ == "__main__":
    main()
