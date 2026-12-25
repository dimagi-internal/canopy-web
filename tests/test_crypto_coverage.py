"""The crypto coverage report (`apps/system/crypto_coverage.py`): counts per alg, per vault,
and what the policy in force would no longer let anyone write (docs/architecture/vault-crypto.md)."""
from __future__ import annotations

import json
from io import StringIO
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command

from apps.agents.models import Agent, AgentCredential, AgentVaultWrap
from apps.common import crypto_policy
from apps.passkeys.models import UserVaultKeyset
from apps.system import crypto_coverage
from apps.workspaces.models import Workspace
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

ROOT = Path(__file__).resolve().parent.parent
V1 = json.loads((ROOT / "docs/vault/zk-v1/zk_v1_vectors.json").read_text())
V3 = json.loads((ROOT / "docs/vault/zk-v3/zk_v3_vectors.json").read_text())


@built_once
def vault():
    user = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=user)
    agent = Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=user, zk_kv=1)
    UserVaultKeyset.objects.create(user=user, public_jwk=V1["inputs"]["user_pub_jwk"], seals=[])
    AgentVaultWrap.objects.create(agent=agent, kv=1, kind="member", user=user, wrap=V1["outputs"]["member_wrap"])
    AgentVaultWrap.objects.create(agent=agent, kv=0, kind="member", user=None, wrap=V1["outputs"]["device_wrap"])
    AgentCredential.objects.create(agent=agent, name="gog-token", value_zk=V3["outputs"]["sealed_value"], kv=1)
    AgentCredential.objects.create(agent=agent, name="old", value_zk=V1["outputs"]["sealed_value"], kv=1)
    return agent


def _only_vault(out):
    (row,) = out["vaults"].values()
    return row


def test_the_report_counts_each_alg_per_vault_at_the_current_kv(vault):
    out = crypto_coverage.report()
    row = _only_vault(out)
    assert row["wraps"] == {"by_alg": {"ecdh-es": 1}, "disallowed": 0}  # the kv 0 wrap is not current
    # zks3: one RSA member entry, one P-256 device entry; zks1: a device and a member entry.
    assert row["sealed"] == {"by_alg": {"ecdh-es": 3, "rsa-oaep-4096": 1}, "disallowed": 0}
    assert out["keys"]["people"] == {"by_alg": {"ecdh-es": 1}, "disallowed": 0}
    assert out["totals"] == {"disallowed": 0}


def test_under_the_target_policy_the_report_shows_what_is_left(vault, settings):
    settings.CRYPTO_POLICY = crypto_policy.TARGET_POLICY
    out = crypto_coverage.report()
    row = _only_vault(out)
    assert row["wraps"]["disallowed"] == 1  # a person's P-256 wrap
    # Every P-256 entry, a Secure Enclave machine's too: no stored wrap stays P-256.
    assert row["sealed"]["disallowed"] == 3
    assert out["keys"]["people"]["disallowed"] == 1
    assert out["totals"]["disallowed"] == 5


def test_the_command_prints_json_and_gates_on_disallowed(vault, settings):
    buf = StringIO()
    call_command("crypto_coverage", stdout=buf)
    assert json.loads(buf.getvalue())["totals"] == {"disallowed": 0}
    settings.CRYPTO_POLICY = crypto_policy.TARGET_POLICY
    buf = StringIO()
    call_command("crypto_coverage", "--disallowed", stdout=buf)
    shown = json.loads(buf.getvalue())
    assert shown["totals"]["disallowed"] == 5 and "policy" not in shown
    assert shown["keys"] == {"people": {"by_alg": {"ecdh-es": 1}, "disallowed": 1}}
    with pytest.raises(SystemExit):
        call_command("crypto_coverage", "--fail-on-disallowed", stdout=StringIO())


def test_sealed_entry_algs_reads_every_sealed_format():
    assert crypto_coverage.sealed_entry_algs(V3["outputs"]["sealed_value"]) == [
        ("member", "rsa-oaep-4096"), ("device", "ecdh-es")]
    zks2 = json.loads((ROOT / "docs/vault/zk-v2/zk_v2_vectors.json").read_text())["outputs"]["sealed_value"]
    assert {a for _, a in crypto_coverage.sealed_entry_algs(zks2)} == {"ecdh-es+mlkem1024"}
    assert crypto_coverage.sealed_entry_algs("zk1:abc") == []
