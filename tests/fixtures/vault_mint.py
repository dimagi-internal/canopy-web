"""A machine that runs an agent, for tests of what canopy-web makes for the agent to store
(`apps/agents/credentials/agent_mints.py`).

`a_machine` gives the agent a vault key (kv 1) wrapped to a box's real ECDH key, and makes every
request carry that box's device proof (stubbed: the proof itself is pinned in
tests/test_device_proof_resolve.py). `Machine.store` then does what `canopy test-person create`
does after asking: open the value locked to the box, unwrap the vault key from the box's copy,
encrypt `zk1` and store it.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import ec
from django.utils import timezone

from apps.agents.credentials import credential_resolve
from apps.agents.models import Agent, AgentVaultWrap
from apps.harness.models import Runner, RunnerDeviceKey


def _ref():
    path = Path(__file__).resolve().parents[2] / "docs" / "vault" / "zk-v1" / "zk_v1_reference.py"
    spec = importlib.util.spec_from_file_location("zk_v1_reference", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ref = _ref()


class Machine:
    def __init__(self, agent, key, ecdh, vk):
        self.agent, self.key, self.ecdh, self.vk = agent, key, ecdh, vk
        self.proving = True

    def open(self, mint: dict) -> str:
        """The plaintext of a value locked to this box (only a test reads it)."""
        return ref.open_sealed_value(mint["value_sealed"], mint["agent_id"], mint["name"], "device",
                                     self.key.ecdh_jkt, self.ecdh)

    def zk1(self, mint: dict, plaintext: str | None = None) -> str:
        """The value as the CLI stores it: `zk1` under the vault key it unwrapped from its copy."""
        vk = ref.unwrap_ecdh_es(mint["wrap"], self.ecdh,
                                ref.device_info(mint["agent_id"], mint["kv"], self.key.ecdh_jkt))
        value = self.open(mint) if plaintext is None else plaintext
        return ref.encrypt_value(vk, mint["agent_id"], mint["name"], mint["kv"], value, os.urandom(12))

    def store(self, client, mint: dict, **body):
        payload = {"kv": mint["kv"], "value_zk": self.zk1(mint), **body}
        return client.put(f"/api/agents/{mint['agent']}/vault/mints/{mint['id']}", payload,
                          content_type="application/json")

    def read(self, stored: str, name: str) -> str:
        """A `zk1` value stored in the agent's vault, as any holder of the vault key reads it."""
        return ref.decrypt_value(self.vk, str(self.agent.pk), name, self.agent.zk_kv, stored)


def a_machine(agent, owner, monkeypatch, name: str = "box") -> Machine:
    """A cloud box of `owner`'s that runs `agent`, with an approved ECDH key and a copy of the
    agent's vault key (kv 1); every request carries its proof while `machine.proving`."""
    runner = Runner.objects.create(name=name, kind=Runner.CLOUD, owner=owner, status=Runner.ONLINE,
                                   workspace=agent.workspace, last_heartbeat_at=timezone.now(), capabilities={})
    ecdh = ec.generate_private_key(ec.SECP256R1())
    key = RunnerDeviceKey.objects.create(
        runner=runner, jkt=f"jkt-sign-{runner.pk}", kind=RunnerDeviceKey.SOFTWARE, status=RunnerDeviceKey.ACTIVE,
        ecdh_public_jwk=ref.jwk(ecdh.public_key()), ecdh_jkt=ref.jkt(ecdh.public_key()))
    Agent.objects.filter(pk=agent.pk).update(zk_kv=1)
    agent.refresh_from_db()
    vk = os.urandom(32)
    AgentVaultWrap.objects.create(agent=agent, kv=1, kind="device", device_key=key, wrap=ref.wrap_ecdh_es(
        vk, ecdh.public_key(), ref.device_info(str(agent.pk), 1, key.ecdh_jkt),
        ec.generate_private_key(ec.SECP256R1()), os.urandom(12)))
    m = Machine(agent, key, ecdh, vk)
    monkeypatch.setattr(credential_resolve, "device_key_from_proof",
                        lambda request, a: ((m.key, None, None) if m.proving and request.META.get("HTTP_AUTHORIZATION")
                                            else (None, "no device proof", None)))
    monkeypatch.setattr(credential_resolve.vault_members, "device_works_for_a_member", lambda a, k: True)
    return m
