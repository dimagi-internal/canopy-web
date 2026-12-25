"""runner/packaging/windows/setup_azure_signing.sh, run against stand-ins for `az` and `gh`."""

import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "runner/packaging/windows/setup_azure_signing.sh"
VALIDATION = "11111111-2222-3333-4444-555555555555"
ACCOUNT_ID = (
    "/subscriptions/sub-1/resourceGroups/canopy-signing/providers/Microsoft.CodeSigning"
    "/codeSigningAccounts/dimagi-canopy-signing"
)
SECRET = "s3cret-value"

AZ = f"""#!/usr/bin/env bash
echo "$*" >> "$CALLS"
case "$*" in
  "account show --query id"*) echo sub-1 ;;
  "account show --query tenantId"*) echo tenant-1 ;;
  "account show --query name"*) echo Pay-As-You-Go ;;
  "rest "*) echo "$OFFER" ;;
  "artifact-signing create"*) touch "$STATE/account" ;;
  "artifact-signing show"*"--query id"*) [ -e "$STATE/account" ] && echo "{ACCOUNT_ID}" ;;
  "artifact-signing show"*accountUri*) echo https://eus.codesigning.azure.net/ ;;
  "artifact-signing certificate-profile show"*) [ -e "$STATE/profile" ] ;;
  "artifact-signing certificate-profile create"*) touch "$STATE/profile" ;;
  "ad signed-in-user show"*) echo me-1 ;;
  "ad app list"*) [ -e "$STATE/app" ] && echo client-1; true ;;
  "ad app create"*) touch "$STATE/app"; echo client-1 ;;
  "ad app credential reset"*) echo "{SECRET}" ;;
  "ad sp list"*) [ -e "$STATE/sp" ] && echo sp-1; true ;;
  "ad sp create"*) touch "$STATE/sp"; echo sp-1 ;;
  "role assignment create"*) [ ! -e "$STATE/no-roles" ] ;;
esac
"""

GH = """#!/usr/bin/env bash
case "$1 $2" in
  "auth status") exit 0 ;;
  "api "*) echo "$ADMIN" ;;
  "secret set") echo "$3=$(cat)" >> "$SECRETS" ;;
esac
"""


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("az", AZ), ("gh", GH)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(stat.S_IRWXU)
    calls, secrets = tmp_path / "calls", tmp_path / "secrets"
    calls.touch()
    secrets.touch()

    def go(*args, answer="y\n", offer="PayAsYouGo_2014-09-01", admin="true"):
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CALLS": str(calls),
            "SECRETS": str(secrets),
            "STATE": str(tmp_path),
            "OFFER": offer,
            "ADMIN": admin,
            "RETRY_SECONDS": "0",
        }
        return subprocess.run(
            ["bash", str(SCRIPT), *args], input=answer, env=env, capture_output=True, text=True, timeout=30
        )

    go.calls, go.secrets, go.state = calls, secrets, tmp_path
    return go


def test_prepare_creates_the_account_and_links_to_the_identity_check(run):
    done = run("prepare")
    assert done.returncode == 0, done.stderr
    calls = run.calls.read_text()
    assert "provider register --namespace Microsoft.CodeSigning --wait" in calls
    assert "Artifact Signing Identity Verifier --assignee-object-id me-1" in calls
    assert f"https://portal.azure.com/#@tenant-1/resource{ACCOUNT_ID}/overview" in done.stdout


def test_prepare_again_keeps_the_account(run):
    assert run("prepare").returncode == 0
    run.calls.write_text("")
    assert run("prepare").returncode == 0
    assert "artifact-signing create" not in run.calls.read_text()


def test_prepare_without_the_role_says_how_to_add_it(run):
    (run.state / "no-roles").touch()
    done = run("prepare")
    assert done.returncode == 0, done.stderr
    assert "Add it by hand" in done.stdout


@pytest.mark.parametrize(
    "how", [{"offer": "FreeTrial_2014-09-01"}, {"offer": "Sponsored_2016-01-01"}, {"answer": "n\n"}]
)
def test_prepare_creates_nothing_on_an_unpaid_subscription_or_a_no(run, how):
    assert run("prepare", **how).returncode == 1
    assert "create" not in run.calls.read_text()


def test_finish_sets_the_six_secrets_and_never_shows_the_client_secret(run):
    (run.state / "account").touch()
    done = run("finish", VALIDATION)
    assert done.returncode == 0, done.stderr
    assert dict(line.split("=", 1) for line in run.secrets.read_text().splitlines()) == {
        "TRUSTED_SIGNING_ENDPOINT": "https://eus.codesigning.azure.net/",
        "TRUSTED_SIGNING_ACCOUNT": "dimagi-canopy-signing",
        "TRUSTED_SIGNING_PROFILE": "canopy-public",
        "AZURE_TENANT_ID": "tenant-1",
        "AZURE_CLIENT_ID": "client-1",
        "AZURE_CLIENT_SECRET": SECRET,
    }
    assert SECRET not in done.stdout + done.stderr
    assert f"--profile-type PublicTrust --identity-validation-id {VALIDATION}" in run.calls.read_text()


def test_finish_again_only_renews_the_client_secret(run):
    (run.state / "account").touch()
    assert run("finish", VALIDATION).returncode == 0
    run.calls.write_text("")
    assert run("finish", VALIDATION).returncode == 0
    calls = run.calls.read_text()
    assert "credential reset --id client-1 --append" in calls
    assert not any(made in calls for made in ("profile create", "app create", "sp create"))


def test_finish_stops_before_azure_when_the_github_login_cannot_set_secrets(run):
    (run.state / "account").touch()
    assert run("finish", VALIDATION, admin="false").returncode == 1
    assert "create" not in run.calls.read_text()
    assert run.secrets.read_text() == ""


@pytest.mark.parametrize("args", [(), ("finish",), ("finish", "Dimagi, Inc."), ("prepare", "extra")])
def test_wrong_arguments_change_nothing(run, args):
    assert run(*args).returncode == 1
    assert "create" not in run.calls.read_text()
