"""canopy-web's deploy role may publish the cloud runner's first-boot seed and nothing
else under canopy/cloud-runner/ (deploy/aws/deploy_roles.py, runner/ec2/publish_seed.sh)."""
from deploy.aws import deploy_roles


def _statements(app):
    return {s["Sid"]: s for s in deploy_roles.policy_for(app, deploy_roles.APPS[app])["Statement"]}


def test_canopy_web_may_write_the_seed_names_only_and_never_read_them():
    st = _statements("canopy-web")["PublishRunnerSeedOnly"]
    assert st["Resource"].endswith(":secret:canopy/cloud-runner/runner-seed*")
    assert set(st["Action"]) == {"secretsmanager:DescribeSecret", "secretsmanager:PutSecretValue",
                                 "secretsmanager:DeleteSecret"}
    every = [a for s in _statements("canopy-web").values() for a in
             (s["Action"] if isinstance(s["Action"], list) else [s["Action"]])]
    assert "secretsmanager:GetSecretValue" not in every
    assert "secretsmanager:ListSecrets" not in every


def test_no_other_deployment_can_touch_the_seed():
    for app in deploy_roles.APPS:
        if app != "canopy-web":
            assert "PublishRunnerSeedOnly" not in _statements(app)
