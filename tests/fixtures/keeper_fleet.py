"""A fleet of zero-knowledge agents for the vault keeper's tests.

`n` agents, each with its own owner, cloud runner, machine and a delegated GitHub
token, and a second machine of that runner waiting for a copy. `shared=True` also has
the first runner run every agent, so it holds every vault key and token."""
from __future__ import annotations

from unittest import mock

from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.credentials import delegations
from apps.agents.models import Agent, AgentAdmin, AgentVaultWrap
from apps.harness.models import Runner, RunnerAssignment
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_workspace
from tests.fixtures.fake_github import FakeGitHub
from tests.fixtures.machines import a_machine


def keeper_fleet(n: int, *, shared: bool, p: str = "a") -> Runner:
    ws = a_workspace()
    fake = FakeGitHub(pr={f"dimagi-internal/{p}{i}": 422 for i in range(n)})
    first = None
    with mock.patch.object(delegations.requests, "get", fake.get), \
            mock.patch.object(delegations.requests, "post", fake.post):
        for i in range(n):
            owner = User.objects.create_user(f"{p}o{i}", f"{p}o{i}@dimagi.com", "pw")
            wsvc.ensure_member(ws, owner, WorkspaceMembership.OWNER)
            agent = Agent.objects.create(slug=f"{p}{i}", name=f"{p}{i}", workspace=ws, owner=owner,
                                         repo_url=f"git@github.com:dimagi-internal/{p}{i}.git", zk_kv=1)
            runner = Runner.objects.create(name=f"{p}-cloud-{i}", kind=Runner.CLOUD, owner=owner, workspace=ws,
                                           last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
            RunnerAssignment.objects.create(agent=agent, runner=runner, rank=0)
            key, _, _ = a_machine(runner, owner)
            if first is None:
                first = (runner, key, owner)
            elif shared:
                AgentAdmin.objects.create(agent=agent, user=first[2])
                RunnerAssignment.objects.create(agent=agent, runner=first[0], rank=1)
                AgentVaultWrap.objects.create(agent=agent, kind=AgentVaultWrap.DEVICE, device_key=first[1],
                                              kv=1, wrap="w")
            delegations.set_github(agent, owner, "github_pat_x")
            AgentVaultWrap.objects.create(agent=agent, kind=AgentVaultWrap.DEVICE, device_key=key, kv=1, wrap="w")
            a_machine(runner, owner)  # approved after the token was sealed: it waits for a keeper
    return first[0]


def keeper_fleet_across_workspaces(n_ws: int, per_ws: int, *, p: str = "x", rotation_due: bool = False,
                                   root_vaults: int = 0, layers_on_box: bool = False,
                                   everyone_in_root: bool = False) -> Runner:
    """The keeper's poll as prod sees it: one cloud box under a parent workspace keeping
    every agent of `n_ws` child workspaces (`per_ws` each), each workspace with its own
    workspace vault (owners' link, attached to the workspace) the box holds a copy of,
    the box's own runner vault, and for every agent a person holding an ACTIVE license on
    a private runner of theirs (so the fleet's serving check asks the license and the
    caller list). Every agent has a delegated token sealed to the box and a second
    machine waiting for a copy."""
    from apps.agents.credentials import workspace_vaults
    from django.db.models import Q

    from apps.agents.models import AgentLicense, AgentVaultEndorsement, RotationCampaign, RotationItem, Vault, VaultKeyWrap

    root = a_workspace(f"{p}root")
    boss = User.objects.create_user(f"{p}boss", f"{p}boss@dimagi.com", "pw")
    wsvc.ensure_member(root, boss, WorkspaceMembership.OWNER)
    box = Runner.objects.create(name=f"{p}-box", kind=Runner.CLOUD, owner=boss, workspace=root,
                                last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    box_key, box_sign, _ = a_machine(box, boss)
    # The box's own device key and its signing key, for a test that resolves as the box.
    box.device_key, box.device_sign = box_key, box_sign
    fake = FakeGitHub(pr={f"dimagi-internal/{p}{j}-{i}": 422 for j in range(n_ws) for i in range(per_ws)})
    with mock.patch.object(delegations.requests, "get", fake.get), \
            mock.patch.object(delegations.requests, "post", fake.post):
        for j in range(n_ws):
            ws = a_workspace(f"{p}w{j}", parent=root)
            for i in range(per_ws):
                tag = f"{p}{j}-{i}"
                owner = User.objects.create_user(f"{tag}o", f"{tag}o@dimagi.com", "pw")
                wsvc.ensure_member(ws, owner, WorkspaceMembership.OWNER)
                user = User.objects.create_user(f"{tag}u", f"{tag}u@dimagi.com", "pw")
                wsvc.ensure_member(ws, user, WorkspaceMembership.EDITOR)
                if everyone_in_root:  # prod: people are admins of the root, so hold a role everywhere
                    wsvc.ensure_member(root, user, WorkspaceMembership.ADMIN)
                agent = Agent.objects.create(slug=tag, name=tag, workspace=ws, owner=owner,
                                             repo_url=f"git@github.com:dimagi-internal/{tag}.git", zk_kv=1)
                AgentAdmin.objects.create(agent=agent, user=boss)
                AgentAdmin.objects.create(agent=agent, user=user)
                RunnerAssignment.objects.create(agent=agent, runner=box, rank=0)
                AgentVaultWrap.objects.create(agent=agent, kind=AgentVaultWrap.DEVICE, device_key=box_key,
                                              kv=1, wrap={"w": 1})
                # A person using the agent on their own machine, by an active license.
                laptop = Runner.objects.create(name=f"{tag}-laptop", kind=Runner.COMPUTER, owner=user,
                                               workspace=ws, private=True, status=Runner.ONLINE,
                                               last_heartbeat_at=timezone.now())
                a_machine(laptop, user)
                AgentLicense.objects.create(agent=agent, user=user, status=AgentLicense.ACTIVE,
                                            basis="admin", issued_at=timezone.now())
                delegations.set_github(agent, owner, "github_pat_x")
                a_machine(box, boss)  # approved after the token was sealed: it waits for a keeper
            # Agents this box does not keep, that the workspace vault serves and someone
            # vouched a machine under (prod: the vault's endorsements come from them).
            for i in range(per_ws):
                other = Agent.objects.create(slug=f"{p}{j}-x{i}", name=f"{p}{j}-x{i}", workspace=ws, owner=boss,
                                             repo_url=f"git@github.com:dimagi-internal/{p}{j}-x{i}.git", zk_kv=1)
                ou = User.objects.create_user(f"{p}{j}-x{i}u", f"{p}{j}-x{i}u@dimagi.com", "pw")
                wsvc.ensure_member(ws, ou, WorkspaceMembership.EDITOR)
                AgentAdmin.objects.create(agent=other, user=ou)
                AgentVaultEndorsement.objects.create(agent=other, kind="device", target=box_key.ecdh_jkt,
                                                     key_jkt="k", endorser=boss, endorser_jkt="e", sig="s")
            shared = workspace_vaults.create(ws, "Shared", by=boss)
            workspace_vaults.attach(shared, workspace=ws, by=boss)
            shared.kv = 1
            shared.save(update_fields=["kv"])
            VaultKeyWrap.objects.create(vault=shared, kv=1, kind="device", device_key=box_key, wrap={"w": 1})
    # `root_vaults` more vaults attached at the root: every agent's turn reads each as a
    # layer under its own (prod's agents read several), and the box holds a copy of each.
    for k in range(root_vaults):
        layer = workspace_vaults.create(root, f"Layer {k}", by=boss)
        workspace_vaults.attach(layer, workspace=root, by=boss)
        layer.kv = 1
        layer.save(update_fields=["kv"])
        VaultKeyWrap.objects.get_or_create(vault=layer, kv=1, device_key=box_key,
                                           defaults={"kind": "device", "wrap": {"w": 1}})
        if layers_on_box:  # also serving the box itself (prod: several vaults attached to a box)
            workspace_vaults.attach(layer, runner=box, by=boss)
    own = workspace_vaults.create_for_runner(box, by=boss)
    own.kv = 1
    own.save(update_fields=["kv"])
    VaultKeyWrap.objects.get_or_create(vault=own, kv=1, device_key=box_key,
                                       defaults={"kind": "device", "wrap": {"w": 1}})
    # A key-rotation campaign under way over every vault, as on prod: each poll asks each
    # vault's live item (what to wrap to, whether to rotate). On prod the items wait for a
    # holder (not due); `rotation_due` makes every vault due, so the keeper rotates each.
    campaign = RotationCampaign.objects.create(reason=f"{p} rotation", mode=RotationCampaign.WHEN_READY)
    lacking = [] if rotation_due else [{"kind": "member", "target": str(boss.pk)}]
    for v in Vault.objects.filter(Q(workspace__parent=root) | Q(pk=own.pk)):
        item = RotationItem.objects.create(campaign=campaign, kind=RotationItem.VAULT, vault=v, lacking=lacking)
        Vault.objects.filter(pk=v.pk).update(rotation_item=item)
    return box
