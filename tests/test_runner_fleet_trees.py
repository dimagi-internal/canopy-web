"""Multi-tree runner fleets (`apps/harness/fleets.py`, `RunnerFleetTree`): one Auto
Scaling group whose every member runs one runner per workspace tree, each isolated as
on a single machine of several runners.

The rules these hold:
- a tree's runners join only under that tree's OWN approval, by a person who may run
  work IN that tree, from a browser behind a passkey; a token cannot, a person of
  another tree cannot, and the fleet's owner must be able to run work there too;
- each tree's runner on a member is its own runner (its own name, key, owner,
  workspace, credential set), and signs in only as itself;
- each tree has its own ECDH key: a tree's vault copies go only to that tree's
  runners, and a member whose runners bring another tree's key is refused whole;
- routing and fail-over stay inside a tree;
- the scaler counts machines: a member is idle, drained and stopped only with every
  runner on it, and one more member is one more runner for every tree.
"""
from __future__ import annotations

import datetime as dt
import json

import pytest
from canopy_sdk.jose import make_dpop_proof
from canopy_sdk.keys import header_jwk
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import handoff, session_row
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.harness import claim, device_keys, fleets, machine_names
from apps.harness.models import (
    Runner,
    RunnerAssignment,
    RunnerCredentialSet,
    RunnerDeviceKey,
    RunnerFleet,
    RunnerFleetReplacement,
    RunnerFleetTree,
    RunnerLeave,
    Turn,
)
from apps.passkeys.testing import grant_step_up
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.runner_fleets import ECDH, FLEETS, GROUP, ROLE, FakeAws, assumed
from tests.fixtures.runner_invitations import PAIR, PAIR_HTU, _pat_client, _proof, make_org

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("fresh_cache")]


@pytest.fixture
def aws(monkeypatch):
    fake = FakeAws()
    monkeypatch.setattr(fleets, "get", lambda region: fake)
    return fake


I1, I2 = "i-0123456789abcdef0", "i-0fedcba9876543210"
SESSIONS = "/api/runner-sessions/"


def _key():
    k = ec.generate_private_key(ec.SECP256R1())
    return k, device_keys.normalize_public_jwk(header_jwk(k))


ECDH_M = _key()[1]   # marshellis's own KMS key
ECDH_X = _key()[1]   # a third tree's


def _person(username, *roles):
    user = get_user_model().objects.create_user(username=username, email=f"{username}@example.org")
    for ws, role in roles:
        WorkspaceMembership.objects.create(workspace=ws, user=user, role=role)
    browser = Client()
    browser.force_login(user)
    grant_step_up(browser)
    return user, browser


@pytest.fixture
def world(aws):
    """jj owns `connect` (the fleet's own tree) and is an editor of `marshellis`, a
    separate root; mo may run work in marshellis only; cy in connect only."""
    org = make_org()
    jj = org["user"]
    m = Workspace.objects.create(slug="marshellis", display_name="Marshellis", created_by=jj)
    WorkspaceMembership.objects.create(workspace=m, user=jj, role=WorkspaceMembership.EDITOR)
    mo, mo_browser = _person("mo", (m, WorkspaceMembership.OWNER))
    cy, cy_browser = _person("cy", (org["ws"], WorkspaceMembership.EDITOR))
    res = _pat_client(org["pat"]).post(FLEETS, data={
        "name": "dimagi", "workspace": "connect", "role_arn": ROLE, "group_name": GROUP,
        "ecdh_public_jwk": ECDH, "min_members": 1, "max_members": 3, "member_turns": 2},
        content_type="application/json")
    assert res.status_code == 201, res.content
    assert org["browser"].post(f"/api/harness/runner-invitations/{res.json()['id']}/approve").status_code == 200
    fleet = RunnerFleet.objects.get(name="dimagi")
    return {"org": org, "jj": jj, "fleet": fleet, "m": m, "mo": mo, "mo_browser": mo_browser,
            "cy": cy, "cy_browser": cy_browser}


def _ask_tree(world, *, workspace="marshellis", ecdh=None, client=None):
    client = client or _pat_client(world["org"]["pat"])
    return client.post(f"{FLEETS}{world['fleet'].pk}/trees",
                       data={"workspace": workspace, "ecdh_public_jwk": ecdh or ECDH_M},
                       content_type="application/json")


def _approve(browser, tree_id, **body):
    return browser.post(f"{FLEETS}trees/{tree_id}/approve", data=body, content_type="application/json")


def _tree(world, *, by="mo") -> RunnerFleetTree:
    res = _ask_tree(world)
    assert res.status_code == 201, res.content
    assert _approve(world[f"{by}_browser"] if by != "jj" else world["org"]["browser"],
                    res.json()["id"]).status_code == 200
    return RunnerFleetTree.objects.get(pk=res.json()["id"])


class Machine:
    """One member: a runner key (private, as its Unix user holds it) per tree."""

    def __init__(self, instance, trees=("marshellis",)):
        self.instance = instance
        self.home = f"dimagi-{instance.removeprefix('i-')}"
        self.keys = {self.home: _key()}
        self.ecdh = {self.home: ECDH}
        for t in trees:
            self.keys[f"{self.home}-{t}"] = _key()
            self.ecdh[f"{self.home}-{t}"] = ECDH_M if t == "marshellis" else ECDH_X

    def entries(self, **override_ecdh):
        return [{"name": n, "public_jwk": k[1], "ecdh_public_jwk": override_ecdh.get(n, self.ecdh[n]),
                 "ecdh_store": "kms-broker", "host": n, "capabilities": {"sessions": True}}
                for n, k in self.keys.items()]

    def join(self, sts, **override_ecdh):
        cache.clear()
        sts.arn = assumed(self.instance)
        body = {"name": self.home, "kind": "cloud", "proof": _proof(PAIR_HTU),
                "runners": self.entries(**override_ecdh)}
        return Client().post(PAIR, data=body, content_type="application/json")

    def sign_in(self, name, runner):
        """`name`'s Unix user signs in as `runner` with the key in its home."""
        htu = f"http://testserver{SESSIONS}"
        return Client().post(SESSIONS, data={"runner": str(runner.pk)}, content_type="application/json",
                             HTTP_DPOP=make_dpop_proof(self.keys[name][0], "POST", htu))


# ---- offering a fleet to another tree --------------------------------------------------

def test_the_owner_offers_the_fleet_to_another_tree_which_waits_for_a_person_of_it(world):
    res = _ask_tree(world)
    assert res.status_code == 201, res.content
    body = res.json()
    assert body["status"] == "pending" and body["workspace"] == "marshellis"
    assert body["approve_url"].endswith(f"/w/marshellis/runner-fleet-trees/{body['id']}")
    assert body["fleet_owner_email"] == "jj@dimagi.com" and body["owner_email"] == ""


def test_the_owner_must_be_able_to_run_work_in_the_tree_they_offer_it_to(world):
    WorkspaceMembership.objects.filter(workspace=world["m"], user=world["jj"]).delete()
    assert _ask_tree(world).status_code == 404
    WorkspaceMembership.objects.create(workspace=world["m"], user=world["jj"], role=WorkspaceMembership.VIEWER)
    assert _ask_tree(world).status_code == 403
    assert not RunnerFleetTree.objects.exists()


def test_only_the_fleets_owner_offers_it(world):
    # mo may run work in marshellis, but the fleet is not theirs: "not found".
    from apps.tokens.models import PersonalToken

    raw, _ = PersonalToken.create_for_user(user=world["mo"], label="workbench")
    assert _ask_tree(world, client=_pat_client(raw)).status_code == 404


@pytest.mark.parametrize("case", ["own-tree", "fleet-key", "same-key-twice", "too-long"])
def test_a_tree_is_refused_when_it_would_share_a_boundary_or_a_key(world, case):
    if case == "own-tree":
        sub = Workspace.objects.create(slug="connect-sub", display_name="Sub", created_by=world["jj"],
                                       parent=world["org"]["ws"])
        WorkspaceMembership.objects.create(workspace=sub, user=world["jj"], role=WorkspaceMembership.OWNER)
        assert _ask_tree(world, workspace="connect-sub", ecdh=_key()[1]).status_code == 422
    elif case == "fleet-key":
        assert _ask_tree(world, ecdh=ECDH).status_code == 422
    elif case == "same-key-twice":
        assert _ask_tree(world).status_code == 201
        x = Workspace.objects.create(slug="xorg", display_name="X", created_by=world["jj"])
        WorkspaceMembership.objects.create(workspace=x, user=world["jj"], role=WorkspaceMembership.OWNER)
        assert _ask_tree(world, workspace="xorg", ecdh=ECDH_M).status_code == 422
        assert _ask_tree(world, workspace="xorg", ecdh=ECDH_X).status_code == 201
    else:
        RunnerFleet.objects.filter(pk=world["fleet"].pk).update(name="d" * 30)
        world["fleet"].refresh_from_db()
        long = "w" * 28
        ws = Workspace.objects.create(slug=long, display_name="L", created_by=world["jj"])
        WorkspaceMembership.objects.create(workspace=ws, user=world["jj"], role=WorkspaceMembership.OWNER)
        assert _ask_tree(world, workspace=long, ecdh=_key()[1]).status_code == 422


# ---- approving: a person of THAT tree, with a passkey ----------------------------------

def test_a_person_of_the_tree_approves_it_and_owns_its_runners(world):
    tree = _tree(world)
    assert tree.status == RunnerFleetTree.ACTIVE and tree.owner == world["mo"]
    # Not the fleet's set: a set has one owner, and mo is not jj.
    assert tree.credential_set.owner == world["mo"] and tree.credential_set != world["fleet"].credential_set


def test_the_fleets_owner_who_administers_the_tree_may_approve_it_alone(world):
    # One person may run a fleet for trees they administer.
    WorkspaceMembership.objects.filter(workspace=world["m"], user=world["jj"]).update(
        role=WorkspaceMembership.ADMIN)
    tree = _tree(world, by="jj")
    assert tree.owner == world["jj"] and tree.credential_set == world["fleet"].credential_set


def test_a_person_of_another_tree_cannot_see_or_approve_it(world):
    tree_id = _ask_tree(world).json()["id"]
    # cy runs work in connect, the fleet's own tree, and nowhere else.
    assert world["cy_browser"].get(f"{FLEETS}trees/{tree_id}").status_code == 404
    assert _approve(world["cy_browser"], tree_id).status_code == 404
    assert RunnerFleetTree.objects.get(pk=tree_id).status == RunnerFleetTree.PENDING


def test_a_viewer_of_the_tree_cannot_approve_it(world):
    tree_id = _ask_tree(world).json()["id"]
    WorkspaceMembership.objects.filter(workspace=world["m"], user=world["mo"]).update(
        role=WorkspaceMembership.VIEWER)
    assert _approve(world["mo_browser"], tree_id).status_code == 404
    assert RunnerFleetTree.objects.get(pk=tree_id).status == RunnerFleetTree.PENDING


def test_the_fleets_owner_cannot_approve_a_tree_they_only_offered(world):
    # jj is an editor of marshellis: enough to offer the fleet, not to approve it.
    tree_id = _ask_tree(world).json()["id"]
    assert world["org"]["browser"].get(f"{FLEETS}trees/{tree_id}").status_code == 200  # theirs to see
    assert _approve(world["org"]["browser"], tree_id).status_code == 403
    assert RunnerFleetTree.objects.get(pk=tree_id).status == RunnerFleetTree.PENDING


def test_an_editor_of_the_tree_who_is_no_admin_cannot_approve_it(world):
    tree_id = _ask_tree(world).json()["id"]
    _, ed = _person("ed", (world["m"], WorkspaceMembership.EDITOR))
    assert ed.get(f"{FLEETS}trees/{tree_id}").status_code == 200
    assert _approve(ed, tree_id).status_code == 403
    assert RunnerFleetTree.objects.get(pk=tree_id).status == RunnerFleetTree.PENDING


def test_the_operator_needs_rights_at_the_trees_root_not_only_at_a_child(world):
    x = Workspace.objects.create(slug="xorg", display_name="X", created_by=world["jj"])
    sub = Workspace.objects.create(slug="xsub", display_name="Xsub", created_by=world["jj"], parent=x)
    WorkspaceMembership.objects.create(workspace=sub, user=world["jj"], role=WorkspaceMembership.EDITOR)
    res = _ask_tree(world, workspace="xsub", ecdh=ECDH_X)
    assert res.status_code == 422, res.content  # its runners would serve all of xorg
    assert not RunnerFleetTree.objects.filter(workspace_id="xsub").exists()


def test_no_token_can_approve_a_tree(world):
    from apps.tokens.models import PersonalToken

    tree_id = _ask_tree(world).json()["id"]
    raw, _ = PersonalToken.create_for_user(user=world["mo"], label="workbench")
    assert _approve(_pat_client(raw), tree_id).status_code == 403
    assert RunnerFleetTree.objects.get(pk=tree_id).status == RunnerFleetTree.PENDING


def test_approving_needs_a_fresh_passkey(world):
    tree_id = _ask_tree(world).json()["id"]
    stale = Client()
    stale.force_login(world["mo"])
    assert _approve(stale, tree_id).status_code == 403
    assert RunnerFleetTree.objects.get(pk=tree_id).status == RunnerFleetTree.PENDING


def test_someone_elses_credential_set_is_not_found(world):
    tree_id = _ask_tree(world).json()["id"]
    assert _approve(world["mo_browser"], tree_id,
                    credential_set=str(world["fleet"].credential_set_id)).status_code == 404


# ---- a member joins with one runner per tree --------------------------------------------

def test_before_its_approval_a_trees_runner_waits_and_the_fleets_own_joins(world, sts, aws):
    _ask_tree(world)
    aws.add(I1)
    box = Machine(I1)
    res = box.join(sts)
    assert res.status_code == 201, res.content
    body = res.json()
    assert list(body["runners"]) == [box.home] and body["waiting"] == [f"{box.home}-marshellis"]
    assert not Runner.objects.filter(fleet_tree__isnull=False).exists()


def test_after_its_approval_each_trees_runner_is_its_own(world, sts, aws):
    tree = _tree(world)
    aws.add(I1)
    box = Machine(I1)
    res = box.join(sts)
    assert res.status_code == 201, res.content
    body = res.json()
    assert body["waiting"] == []
    home = Runner.objects.get(pk=body["runners"][box.home])
    mine = Runner.objects.get(pk=body["runners"][f"{box.home}-marshellis"])
    assert home.owner == world["jj"] and home.workspace_id == "connect" and home.fleet_tree is None
    assert mine.owner == world["mo"] and mine.workspace_id == "marshellis" and mine.fleet_tree == tree
    assert mine.capabilities["serves"] == {"kind": "tree", "root": "marshellis"}
    assert mine.credential_set == tree.credential_set and mine.machine_id == home.machine_id
    assert set(mine.enrollments.values_list("workspace_id", flat=True)) == {"marshellis"}
    key = RunnerDeviceKey.objects.get(pk=body["device_keys"][mine.name])
    # Its ECDH key is the TREE's, approved by the person who approved the tree.
    assert key.ecdh_jkt == device_keys.thumbprint(ECDH_M) and key.ecdh_approved_by == world["mo"]
    assert key.approved_by == world["mo"]
    # Again: re-attached, nothing new.
    again = box.join(sts)
    assert again.status_code == 200 and again.json()["runners"] == body["runners"]
    assert Runner.objects.filter(fleet=world["fleet"]).count() == 2


def test_each_runner_signs_in_as_itself_only(world, sts, aws):
    _tree(world)
    aws.add(I1)
    box = Machine(I1)
    ids = box.join(sts).json()["runners"]
    home, mine = Runner.objects.get(pk=ids[box.home]), Runner.objects.get(pk=ids[f"{box.home}-marshellis"])
    assert box.sign_in(f"{box.home}-marshellis", mine).status_code == 201
    assert box.sign_in(box.home, home).status_code == 201
    # The connect runner's key is not the marshellis runner, nor the reverse.
    assert box.sign_in(box.home, mine).status_code == 401
    assert box.sign_in(f"{box.home}-marshellis", home).status_code == 401
    # The instance role (root's) is the fleet's own tree's member, never another tree's runner.
    sts.arn = assumed(I1)
    res = Client().post(SESSIONS, data={"runner": str(mine.pk)}, content_type="application/json",
                        HTTP_X_CANOPY_AWS_PROOF=_proof(f"http://testserver{SESSIONS}"))
    assert res.status_code == 401


@pytest.mark.parametrize("case", ["fleet-key-on-tree", "tree-key-on-home", "one-key-twice"])
def test_a_member_whose_runners_cross_keys_is_refused_whole(world, sts, aws, case):
    _tree(world)
    aws.add(I1)
    box = Machine(I1)
    tree_name = f"{box.home}-marshellis"
    override = {"fleet-key-on-tree": {tree_name: ECDH},
                "tree-key-on-home": {box.home: ECDH_M},
                "one-key-twice": {box.home: ECDH_X, tree_name: ECDH_X}}[case]
    assert box.join(sts, **override).status_code == 401
    assert not Runner.objects.exists()


def test_a_runner_named_for_no_tree_of_the_fleet_is_refused(world, sts, aws):
    _tree(world)
    aws.add(I1)
    box = Machine(I1, trees=("marshellis", "elsewhere"))
    assert box.join(sts).status_code == 401
    assert not Runner.objects.exists()


@pytest.mark.parametrize("who", ["tree-owner", "fleet-owner"])
def test_a_tree_whose_owner_or_operator_lost_it_stops_taking_runners(world, sts, aws, who):
    _tree(world)
    user = world["mo"] if who == "tree-owner" else world["jj"]
    WorkspaceMembership.objects.filter(workspace=world["m"], user=user).update(role=WorkspaceMembership.VIEWER)
    aws.add(I1)
    box = Machine(I1)
    res = box.join(sts)
    assert res.status_code == 201
    assert res.json()["waiting"] == [f"{box.home}-marshellis"]
    assert not Runner.objects.filter(fleet_tree__isnull=False).exists()


# ---- keys and vault copies stay in their tree --------------------------------------------

def test_a_trees_vault_copies_go_to_its_runners_only(world, sts, aws):
    from apps.agents.models import VaultKeyWrap

    tree = _tree(world)
    aws.add(I1)
    aws.add(I2)
    one = Machine(I1)
    ids = one.join(sts).json()["runners"]
    mine = Runner.objects.get(pk=ids[f"{one.home}-marshellis"])
    home = Runner.objects.get(pk=ids[one.home])
    vault = tree.credential_set.vaults.get()
    assert vault.workspace_id == "marshellis"
    type(vault).objects.filter(pk=vault.pk).update(kv=1)
    VaultKeyWrap.objects.create(vault=vault, kv=1, kind=VaultKeyWrap.DEVICE,
                                device_key=mine.device_keys.get(), wrap={"alg": "ecdh-es", "ct": "m"})
    fleets.refresh_wraps(tree)
    fleets.refresh_wraps(world["fleet"])
    tree.refresh_from_db()
    world["fleet"].refresh_from_db()
    assert tree.vault_wraps == {str(vault.pk): {"kv": 1, "wrap": {"alg": "ecdh-es", "ct": "m"}}}
    assert world["fleet"].vault_wraps == {}  # never the fleet's own tree's copy
    # The tree's copy is never given to the connect runner's key, even on the same machine…
    home_key = RunnerDeviceKey.objects.get(runner=home, kind=RunnerDeviceKey.SOFTWARE)
    assert fleets._give_wraps(tree, home_key) == 0
    # …and a key of the tree's runner is never given the fleet's own copies.
    world["fleet"].vault_wraps = {str(vault.pk): {"kv": 1, "wrap": {"ct": "x"}}}
    assert fleets._give_wraps(world["fleet"], mine.device_keys.get()) == 0
    # The next member's marshellis runner gets the tree's copy, with no one.
    two = Machine(I2)
    ids2 = two.join(sts).json()["runners"]
    w = VaultKeyWrap.objects.get(vault=vault, device_key__runner_id=ids2[f"{two.home}-marshellis"])
    assert w.wrap == {"alg": "ecdh-es", "ct": "m"}
    assert not VaultKeyWrap.objects.filter(vault=vault, device_key__runner_id=ids2[two.home]).exists()


# ---- routing and fail-over stay in a tree ------------------------------------------------

def _member(world, instance, tree=None, *, online=True):
    fleet = world["fleet"]
    now = timezone.now()
    name = fleets.member_name(fleet, instance) + (f"-{tree.workspace_id}" if tree else "")
    return Runner.objects.create(
        name=name, kind=Runner.CLOUD, owner=tree.owner if tree else fleet.owner,
        workspace_id=tree.workspace_id if tree else fleet.workspace_id, fleet=fleet, fleet_tree=tree,
        instance_id=instance, credential_set=(tree or fleet).credential_set, power=Runner.POWER_ON,
        power_changed_at=now - dt.timedelta(hours=2),
        status=Runner.ONLINE if online else Runner.DISCONNECTED,
        last_heartbeat_at=now if online else now - dt.timedelta(hours=1), capabilities={"sessions": True})


@pytest.fixture
def two_trees(world, aws):
    tree = _tree(world)
    aws.add(I1)
    world["tree"] = tree
    world["h1"], world["m1"] = _member(world, I1), _member(world, I1, tree)
    world["echo"] = Agent.objects.create(slug="echo", name="Echo", workspace=world["org"]["ws"], owner=world["jj"])
    world["mara"] = Agent.objects.create(slug="mara", name="Mara", workspace=world["m"], owner=world["mo"])
    RunnerAssignment.objects.create(agent=world["echo"], runner=world["h1"], rank=0)
    RunnerAssignment.objects.create(agent=world["mara"], runner=world["m1"], rank=0)
    return world


def _agents(runner):
    return sorted(RunnerAssignment.objects.filter(runner=runner).values_list("agent__slug", flat=True))


def test_each_tree_is_routed_as_itself(two_trees, aws):
    w = two_trees
    aws.add(I2)
    h2, m2 = _member(w, I2), _member(w, I2, w["tree"])
    fleets.tick()
    assert _agents(w["h1"]) == _agents(h2) == ["echo"]
    assert _agents(w["m1"]) == _agents(m2) == ["mara"]
    w["fleet"].refresh_from_db()
    w["tree"].refresh_from_db()
    assert all('"mara"' not in k and str(w["mara"].pk) not in k for k in w["fleet"].routing)
    assert any(str(w["mara"].pk) in k for k in w["tree"].routing)


def test_a_chat_on_a_gone_trees_runner_moves_to_that_trees_runner_only(two_trees, aws):
    w = two_trees
    aws.add(I2)
    aws.desired = 2
    h2 = _member(w, I2)
    RunnerAssignment.objects.create(agent=w["mara"], runner=_member(w, I2, w["tree"]), rank=1)
    m2 = Runner.objects.get(fleet_tree=w["tree"], instance_id=I2)
    session = Session.objects.create(workspace=w["m"], created_by=w["mo"], agent=w["mara"])
    RunnerBinding.objects.create(session=session, runner=w["m1"], session_key="abc", host="h")
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_API, idempotency_key="chat-1",
                        prompt="hello", enqueued_by=w["mo"])
    aws.instances[I1]["lifecycle"] = "Warmed:Stopped"
    Runner.objects.filter(instance_id=I1).update(
        status=Runner.DISCONNECTED, last_heartbeat_at=timezone.now() - dt.timedelta(minutes=5))
    fleets.tick()
    session.runner_binding.refresh_from_db()
    assert session.runner_binding.runner_id == m2.pk != h2.pk


def test_with_no_runner_of_its_tree_left_a_chat_is_not_moved_to_another_trees(two_trees, aws):
    w = two_trees
    aws.add(I2)
    aws.desired = 2
    _member(w, I2)  # a connect runner only
    session = Session.objects.create(workspace=w["m"], created_by=w["mo"], agent=w["mara"])
    RunnerBinding.objects.create(session=session, runner=w["m1"], session_key="abc", host="h")
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_API, idempotency_key="chat-1",
                        prompt="hello", enqueued_by=w["mo"])
    aws.instances[I1]["lifecycle"] = "Warmed:Stopped"
    Runner.objects.filter(instance_id=I1).update(
        status=Runner.DISCONNECTED, last_heartbeat_at=timezone.now() - dt.timedelta(minutes=5))
    fleets.tick()
    session.runner_binding.refresh_from_db()
    assert session.runner_binding.runner_id == w["m1"].pk


# ---- the scaler counts machines ---------------------------------------------------------

def _turn(agent, key, *, age_seconds=0, **kw):
    turn = Turn.objects.create(agent=agent, origin=Turn.ORIGIN_API, idempotency_key=key, routing=Turn.ANY, **kw)
    if age_seconds:
        Turn.objects.filter(pk=turn.pk).update(created_at=timezone.now() - dt.timedelta(seconds=age_seconds))
    return turn


def test_a_machine_with_one_busy_runner_is_never_drained(two_trees, aws):
    w = two_trees
    aws.add(I2)
    aws.desired = 2
    h2, m2 = _member(w, I2), _member(w, I2, w["tree"])
    Runner.objects.filter(instance_id=I1).update(power_changed_at=timezone.now())  # I1 recently active
    _turn(w["mara"], "running", status=Turn.RUNNING, claimed_by=m2, claimed_at=timezone.now())
    fleets.tick()
    # I2's connect runner is idle, but its marshellis runner is busy: the machine stays.
    assert not RunnerLeave.objects.filter(runner__in=[h2, m2]).exists()


def test_an_idle_machine_is_emptied_and_deleted_with_all_its_runners(two_trees, aws):
    w = two_trees
    aws.add(I2)
    aws.desired = 2
    _member(w, I2), _member(w, I2, w["tree"])
    fleets.tick()
    leaves = list(RunnerLeave.objects.select_related("runner", "to_runner"))
    assert len(leaves) == 2 and len({x.runner.instance_id for x in leaves}) == 1
    for x in leaves:
        # Each to its own tree's runner, as that runner's owner.
        assert x.to_runner.fleet_tree_id == x.runner.fleet_tree_id and x.started_by_id == x.runner.owner_id
        assert claim.claim_next_turn(x.runner) is None
    fleets.tick()
    iid = leaves[0].runner.instance_id
    assert set(Runner.objects.filter(instance_id=iid).values_list("power", flat=True)) == {Runner.POWER_STOPPED}
    assert aws.calls == [("protect", iid, False), ("desired", 1)]


def test_work_for_one_tree_keeps_a_machine_being_emptied_for_both(two_trees, aws):
    w = two_trees
    aws.add(I2)
    aws.desired = 2
    h2, m2 = _member(w, I2), _member(w, I2, w["tree"])
    Runner.objects.filter(instance_id=I1).update(power_changed_at=timezone.now())
    fleets.tick()
    assert set(RunnerLeave.objects.values_list("runner_id", flat=True)) == {h2.pk, m2.pk}
    _turn(w["mara"], "k1", age_seconds=120)
    fleets.tick()
    assert not RunnerLeave.objects.exists() and aws.calls == []


def test_growth_counts_machines_not_runners(two_trees, aws):
    w = two_trees
    RunnerFleet.objects.filter(pk=w["fleet"].pk).update(max_members=5)
    for i in range(3):
        _turn(w["mara"], f"m{i}", age_seconds=120)
    fleets.tick()
    # One machine in service (two runners on it): 3 waiting / 2 turns a member → 2 more
    # (counting runners would have asked for 4).
    assert aws.calls == [("desired", 3)]


def test_a_machine_back_from_the_warm_pool_is_protected_once(two_trees, aws):
    aws.instances[I1]["protected"] = False
    fleets.tick()
    assert aws.calls == [("protect", I1, True)]


# ---- withdrawing a tree ------------------------------------------------------------------

def test_retiring_a_tree_retires_its_runners_at_once_and_only_its(two_trees, aws):
    w = two_trees
    running = _turn(w["mara"], "running", status=Turn.RUNNING, claimed_by=w["m1"], claimed_at=timezone.now())
    res = w["mo_browser"].post(f"{FLEETS}trees/{w['tree'].pk}/retire")
    assert res.status_code == 200 and res.json()["status"] == "retired"
    assert Runner.objects.get(pk=w["m1"].pk).status == Runner.RETIRED
    assert Runner.objects.get(pk=w["h1"].pk).status != Runner.RETIRED
    running.refresh_from_db()
    assert running.status == Turn.QUEUED and running.claimed_by_id is None


def test_someone_else_cannot_retire_a_tree(two_trees):
    w = two_trees
    other, browser = _person("zed", (w["m"], WorkspaceMembership.EDITOR))
    assert browser.post(f"{FLEETS}trees/{w['tree'].pk}/retire").status_code == 403
    assert RunnerFleetTree.objects.get(pk=w["tree"].pk).status == RunnerFleetTree.ACTIVE


def test_a_retired_tree_is_asked_for_and_approved_from_the_start(two_trees, sts, aws):
    w = two_trees
    fleets.retire_tree(w["tree"])
    res = _ask_tree(w)
    assert res.status_code == 201 and res.json()["status"] == "pending" and res.json()["owner_email"] == ""
    tree = RunnerFleetTree.objects.get(pk=w["tree"].pk)
    assert tree.vault_wraps == {} and tree.routing == {} and tree.credential_set is None


def test_the_fleet_lists_its_trees_and_their_runners(two_trees):
    w = two_trees
    body = w["org"]["browser"].get(f"{FLEETS}{w['fleet'].pk}").json()
    assert [m["name"] for m in body["members"]] == [w["h1"].name]
    assert [(t["workspace"], [m["name"] for m in t["members"]]) for t in body["trees"]] == [
        ("marshellis", [w["m1"].name])]
    assert RunnerCredentialSet.objects.filter(owner=w["mo"]).count() == 1


# ---- review follow-ups: losing access, keys, copies, draining --------------------------

@pytest.mark.parametrize("who", ["tree-owner", "fleet-owner"])
def test_the_tick_holds_then_retires_a_tree_whose_owner_or_operator_lost_it(two_trees, aws, who):
    w = two_trees
    user = w["mo"] if who == "tree-owner" else w["jj"]
    # mo stays a member, but no admin; jj stays a member, but cannot run work.
    WorkspaceMembership.objects.filter(workspace=w["m"], user=user).update(
        role=WorkspaceMembership.EDITOR if who == "tree-owner" else WorkspaceMembership.VIEWER)
    t0 = timezone.now()
    fleets.tick(t0)
    # Held at once: up, but it claims nothing; nothing is retired yet.
    tree = RunnerFleetTree.objects.get(pk=w["tree"].pk)
    assert tree.status == RunnerFleetTree.ACTIVE and tree.lost_since is not None and tree.lost_reason
    m1 = Runner.objects.get(pk=w["m1"].pk)
    assert m1.power == Runner.POWER_HELD and m1.status != Runner.RETIRED and not m1.wakeable
    _turn(w["mara"], "k1")
    assert claim.claim_next_turn(m1) is None
    assert Runner.objects.get(pk=w["h1"].pk).power == Runner.POWER_ON
    # Still missing after the grace: retired.
    fleets.tick(t0 + fleets.tree_grace() + dt.timedelta(seconds=1))
    assert RunnerFleetTree.objects.get(pk=w["tree"].pk).status == RunnerFleetTree.RETIRED
    assert Runner.objects.get(pk=w["m1"].pk).status == Runner.RETIRED
    assert Runner.objects.get(pk=w["h1"].pk).status != Runner.RETIRED
    from apps.events.models import Activity

    fact = Activity.objects.get(kind="runner.fleet.tree_retired")
    assert fact.workspace_id == "marshellis" and fact.meta["retired"] == 1


def test_any_admin_of_the_trees_root_may_withdraw_it_and_it_is_recorded_there(two_trees):
    from apps.events.models import Activity

    w = two_trees
    _, admin = _person("ada2", (w["m"], WorkspaceMembership.ADMIN))
    assert admin.post(f"{FLEETS}trees/{w['tree'].pk}/retire").status_code == 200
    assert RunnerFleetTree.objects.get(pk=w["tree"].pk).status == RunnerFleetTree.RETIRED
    fact = Activity.objects.get(kind="runner.fleet.tree_retired")
    assert fact.workspace_id == "marshellis" and fact.actor_id is not None


def test_a_new_approver_never_receives_an_earlier_approvers_vault_copies(world, sts, aws):
    """P1 approves, a runner holds P1's vault key, P1 withdraws; the operator offers the
    tree again with the same key and P2 approves: P2's runners get nothing of P1's."""
    from apps.agents.models import VaultKeyWrap

    tree = _tree(world)                     # P1 = mo
    aws.add(I1)
    aws.add(I2)
    one = Machine(I1)
    mine = Runner.objects.get(pk=one.join(sts).json()["runners"][f"{one.home}-marshellis"])
    vault = tree.credential_set.vaults.get()
    type(vault).objects.filter(pk=vault.pk).update(kv=1)
    VaultKeyWrap.objects.create(vault=vault, kv=1, kind=VaultKeyWrap.DEVICE,
                                device_key=mine.device_keys.get(), wrap={"ct": "p1"})
    fleets.refresh_wraps(tree)
    assert RunnerFleetTree.objects.get(pk=tree.pk).vault_wraps
    fleets.retire_tree(RunnerFleetTree.objects.get(pk=tree.pk))
    tree.refresh_from_db()
    assert tree.vault_wraps == {}
    assert not VaultKeyWrap.objects.filter(device_key__runner=mine).exists()   # a retired runner holds none
    assert _ask_tree(world).status_code == 201                                  # the same key, the same tree
    p2, p2_browser = _person("pe", (world["m"], WorkspaceMembership.ADMIN))
    assert _approve(p2_browser, tree.pk).status_code == 200
    two = Machine(I2)
    theirs = two.join(sts).json()["runners"][f"{two.home}-marshellis"]
    tree.refresh_from_db()
    fleets.refresh_wraps(tree)
    tree.refresh_from_db()
    assert tree.owner == p2 and tree.vault_wraps == {}
    assert not VaultKeyWrap.objects.filter(device_key__runner_id=theirs).exists()


def test_copies_are_read_only_from_the_trees_current_owners_live_runners(world, sts, aws):
    from apps.agents.models import VaultKeyWrap

    tree = _tree(world)
    aws.add(I1)
    box = Machine(I1)
    box.join(sts)
    vault = tree.credential_set.vaults.get()
    type(vault).objects.filter(pk=vault.pk).update(kv=1)
    # A runner of the tree that is not its owner's (or retired) holds a copy: never read.
    stray = _member(world, I2, tree)
    Runner.objects.filter(pk=stray.pk).update(owner=world["jj"])
    stray.refresh_from_db()
    key = RunnerDeviceKey.objects.create(runner=stray, kind=RunnerDeviceKey.SOFTWARE, public_jwk=_key()[1],
                                         jkt="stray", status=RunnerDeviceKey.ACTIVE, ecdh_public_jwk=ECDH_M,
                                         ecdh_jkt=device_keys.thumbprint(ECDH_M))
    VaultKeyWrap.objects.create(vault=vault, kv=1, kind=VaultKeyWrap.DEVICE, device_key=key, wrap={"ct": "x"})
    fleets.refresh_wraps(tree)
    assert RunnerFleetTree.objects.get(pk=tree.pk).vault_wraps == {}
    # …and never given one.
    tree.vault_wraps = {str(vault.pk): {"kv": 1, "wrap": {"ct": "t"}}}
    VaultKeyWrap.objects.filter(device_key=key).delete()
    assert fleets._give_wraps(tree, key) == 0


@pytest.mark.parametrize("case", ["another-trees-key", "retired-trees-key", "a-runners-old-key"])
def test_a_key_the_fleet_ever_used_is_never_another_trees(world, case):
    x = Workspace.objects.create(slug="xorg", display_name="X", created_by=world["jj"])
    WorkspaceMembership.objects.create(workspace=x, user=world["jj"], role=WorkspaceMembership.OWNER)
    tree = _tree(world)
    if case == "retired-trees-key":
        fleets.retire_tree(tree)
        reused = ECDH_M
    elif case == "another-trees-key":
        reused = ECDH_M
    else:
        old = _key()[1]
        m = _member(world, I1, tree)
        RunnerDeviceKey.objects.create(runner=m, kind=RunnerDeviceKey.SOFTWARE, public_jwk=_key()[1], jkt="o",
                                       status=RunnerDeviceKey.REVOKED, ecdh_public_jwk=old,
                                       ecdh_jkt=device_keys.thumbprint(old))
        reused = old
    assert _ask_tree(world, workspace="xorg", ecdh=reused).status_code == 422
    # The same tree may be offered again with its own key.
    if case == "retired-trees-key":
        assert _ask_tree(world, ecdh=ECDH_M).status_code == 201


def test_a_re_attach_never_puts_back_a_machine_being_deleted(world, sts, aws):
    tree = _tree(world)
    aws.add(I1)
    box = Machine(I1)
    ids = box.join(sts).json()["runners"]
    Runner.objects.filter(pk__in=ids.values()).update(power=Runner.POWER_STOPPED)
    RunnerFleetReplacement.objects.create(fleet=tree.fleet, instance_id=I1, reason="idle", status="deleting")
    assert box.join(sts).status_code == 200      # canopy-pair asking again for a waiting tree
    assert set(Runner.objects.filter(pk__in=ids.values()).values_list("power", flat=True)) == {
        Runner.POWER_STOPPED}


def test_removing_a_machine_records_no_other_trees_runner_name(two_trees, aws):
    from apps.events.models import Activity

    w = two_trees
    aws.add(I2)
    aws.desired = 2
    _member(w, I2), _member(w, I2, w["tree"])
    fleets.tick()
    fleets.tick()
    fact = Activity.objects.filter(kind="runner.fleet.scaled").latest("pk")
    assert fact.workspace_id == "connect"
    assert "marshellis" not in json.dumps(fact.meta) and fact.meta["instance"] in (I1, I2)


def test_a_held_tree_whose_right_comes_back_is_restored_with_nothing_lost(two_trees, aws, settings):
    from apps.agents.models import VaultKeyWrap

    w = two_trees
    fleets.tick()
    w["tree"].refresh_from_db()
    routing = dict(w["tree"].routing)
    assert routing
    WorkspaceMembership.objects.filter(workspace=w["m"], user=w["mo"]).update(role=WorkspaceMembership.EDITOR)
    fleets.tick()
    tree = RunnerFleetTree.objects.get(pk=w["tree"].pk)
    assert tree.lost_since is not None
    # Held: a new key of the tree is given no copy.
    tree.vault_wraps = {"00000000-0000-0000-0000-000000000001": {"kv": 1, "wrap": {"ct": "x"}}}
    key = RunnerDeviceKey.objects.create(runner=w["m1"], kind=RunnerDeviceKey.SOFTWARE, public_jwk=_key()[1],
                                         jkt="k-held", status=RunnerDeviceKey.ACTIVE, ecdh_public_jwk=ECDH_M,
                                         ecdh_jkt=device_keys.thumbprint(ECDH_M))
    assert fleets._give_wraps(tree, key) == 0
    assert not VaultKeyWrap.objects.filter(device_key=key).exists()
    # The right is back: restored on the next tick, its routing and runner untouched.
    WorkspaceMembership.objects.filter(workspace=w["m"], user=w["mo"]).update(role=WorkspaceMembership.OWNER)
    fleets.tick()
    tree = RunnerFleetTree.objects.get(pk=w["tree"].pk)
    assert tree.status == RunnerFleetTree.ACTIVE and tree.lost_since is None and tree.routing == routing
    assert Runner.objects.get(pk=w["m1"].pk).power == Runner.POWER_ON


def test_the_grace_is_a_setting(two_trees, aws, settings):
    settings.RUNNER_FLEET_TREE_GRACE_S = 60
    w = two_trees
    WorkspaceMembership.objects.filter(workspace=w["m"], user=w["mo"]).update(role=WorkspaceMembership.EDITOR)
    t0 = timezone.now()
    fleets.tick(t0)
    fleets.tick(t0 + dt.timedelta(seconds=61))
    assert RunnerFleetTree.objects.get(pk=w["tree"].pk).status == RunnerFleetTree.RETIRED


def test_a_trees_workspace_moved_into_another_root_is_held(two_trees, aws):
    """Two runners on one machine never serve one root: a tree whose workspace moves
    under the fleet's own root is held (then retired after the grace)."""
    w = two_trees
    Workspace.objects.filter(slug="marshellis").update(parent=w["org"]["ws"])
    fleets.tick()
    tree = RunnerFleetTree.objects.get(pk=w["tree"].pk)
    assert tree.lost_since is not None and "fleet's own tree" in tree.lost_reason
    assert Runner.objects.get(pk=w["m1"].pk).power == Runner.POWER_HELD


def test_a_held_tree_holds_no_machine_up(two_trees, aws):
    w = two_trees
    aws.add(I2)
    aws.desired = 2
    _member(w, I2), _member(w, I2, w["tree"])
    WorkspaceMembership.objects.filter(workspace=w["m"], user=w["mo"]).update(role=WorkspaceMembership.EDITOR)
    fleets.tick()
    # One machine (its connect runner idle, its marshellis runner held) is drained…
    (leave,) = RunnerLeave.objects.select_related("runner")
    assert leave.runner.fleet_tree_id is None
    fleets.tick()
    iid = leave.runner.instance_id
    assert set(Runner.objects.filter(instance_id=iid).values_list("power", flat=True)) == {Runner.POWER_STOPPED}


def test_work_only_a_held_tree_could_take_grows_nothing(two_trees, aws):
    w = two_trees
    RunnerFleet.objects.filter(pk=w["fleet"].pk).update(max_members=5)
    WorkspaceMembership.objects.filter(workspace=w["m"], user=w["mo"]).update(role=WorkspaceMembership.EDITOR)
    for i in range(3):
        _turn(w["mara"], f"m{i}", age_seconds=120)
    fleets.tick()
    assert ("desired", 3) not in aws.calls and not any(c[0] == "desired" for c in aws.calls)


def test_a_machine_whose_leaving_runner_still_owes_work_is_never_deleted(two_trees, aws, monkeypatch):
    """A leaving runner that still owes a handoff keeps its whole machine up (`RunnerLeave`),
    whichever tree it serves, while its other runner sits idle or held."""
    from apps.canopy_sessions import runner_leave

    w = two_trees
    aws.add(I2)
    aws.desired = 2
    _member(w, I2)
    m2 = _member(w, I2, w["tree"])
    Runner.objects.filter(instance_id=I1).update(power_changed_at=timezone.now())   # I1 is busy-ish
    RunnerLeave.objects.create(runner=m2, to_any=True)
    monkeypatch.setattr(runner_leave, "owes", lambda r: (int(r.pk == m2.pk), []))
    fleets.tick()
    fleets.tick()
    assert not Runner.objects.filter(instance_id=I2, power=Runner.POWER_STOPPED).exists()
    assert ("desired", 1) not in aws.calls


# ---- each organisation names the fleet its own way (`RunnerFleetTree.display_name`) ------
# The people of the fleet's own tree see its name; another tree's people see that tree's
# (`<workspace>-fleet-<n>`, renamed by the fleet's owner), never the fleet's, in pickers,
# runner lists, a session's header and move messages. Runner names and ids do not change.

HOME = "dimagi"          # the fleet's own name (`world`)
SHORT = I1.removeprefix("i-")[:6]


def _names(body) -> str:
    """Every fleet or runner name a response shows a person, in one string."""
    return json.dumps(body)


def _runner_rows(client, ws):
    res = client.get(f"/api/w/{ws}/harness/runners/")
    assert res.status_code == 200, res.content
    return res.json()


def test_a_tree_is_named_for_its_workspace_when_it_is_offered(two_trees):
    w = two_trees
    assert w["tree"].display_name == "marshellis-fleet-1"
    body = w["org"]["browser"].get(f"{FLEETS}{w['fleet'].pk}").json()
    assert [t["name"] for t in body["trees"]] == ["marshellis-fleet-1"]


def test_the_default_name_is_the_first_free_one():
    assert fleets.default_tree_name("acme") == "acme-fleet-1"


def test_the_default_name_counts_past_names_in_use(two_trees):
    w = two_trees
    RunnerFleetTree.objects.filter(pk=w["tree"].pk).update(display_name="acme-fleet-1")
    assert fleets.default_tree_name("acme") == "acme-fleet-2"
    w["fleet"].name = "acme-fleet-2"
    w["fleet"].save(update_fields=["name"])
    assert fleets.default_tree_name("acme") == "acme-fleet-3"


def test_a_member_of_the_other_tree_never_sees_the_fleets_own_name(two_trees):
    w = two_trees
    rows = _runner_rows(w["mo_browser"], "marshellis")
    mine = next(r for r in rows if r["id"] == str(w["m1"].pk))
    assert mine["fleet_name"] == "marshellis-fleet-1"
    assert mine["display_name"] == f"marshellis-fleet-1 · machine {SHORT}"
    assert mine["machine"] == "marshellis-fleet-1"
    shown = [{k: r[k] for k in ("fleet_name", "display_name", "machine")} for r in rows]
    assert HOME not in _names(shown)
    # The runner itself is unchanged: its name is what the box and routing key on.
    assert mine["name"] == w["m1"].name


def test_a_member_of_the_fleets_own_tree_sees_no_change(two_trees):
    w = two_trees
    rows = _runner_rows(w["org"]["browser"], "connect")
    home = next(r for r in rows if r["id"] == str(w["h1"].pk))
    assert home["fleet_name"] == HOME
    assert home["display_name"] == home["name"] == w["h1"].name
    assert home["machine"] == w["h1"].machine_name()
    assert "marshellis-fleet" not in _names(rows)


def test_the_pickers_name_the_fleet_as_the_tree_does(two_trees):
    w = two_trees
    res = w["mo_browser"].get("/api/agents/mara/pinnable-runners")
    assert res.status_code == 200, res.content
    fleet_rows = [r for r in res.json() if r["fleet_id"]]
    assert fleet_rows and {r["fleet_name"] for r in fleet_rows} == {"marshellis-fleet-1"}
    res = w["org"]["browser"].get("/api/agents/echo/pinnable-runners")
    assert {r["fleet_name"] for r in res.json() if r["fleet_id"]} == {HOME}


def test_the_topology_names_the_tree_runner_by_its_tree(two_trees):
    w = two_trees
    body = w["mo_browser"].get("/api/workspaces/marshellis/runner-topology").json()
    row = next(r for r in body["runners"] if r["id"] == str(w["m1"].pk))
    assert row["display_name"] == f"marshellis-fleet-1 · machine {SHORT}"
    assert row["machine"] == "marshellis-fleet-1"
    home = w["org"]["browser"].get("/api/workspaces/connect/runner-topology").json()
    row = next(r for r in home["runners"] if r["id"] == str(w["h1"].pk))
    assert row["display_name"] == w["h1"].name


def test_a_sessions_header_and_move_lines_use_the_trees_name(two_trees):
    w = two_trees
    m1 = Runner.objects.select_related("fleet", "fleet_tree").get(pk=w["m1"].pk)
    h1 = Runner.objects.select_related("fleet", "fleet_tree").get(pk=w["h1"].pk)
    assert session_row._runner_fleet(m1)["name"] == "marshellis-fleet-1"
    assert session_row._runner_fleet(h1)["name"] == HOME
    assert handoff._where(m1, same_fleet=True) == f"a new machine in marshellis-fleet-1 ({SHORT})"
    assert handoff._where(h1, same_fleet=False) == f"{HOME} ({SHORT})"
    assert machine_names.runner_label(m1) == f"marshellis-fleet-1 · machine {SHORT}"
    assert machine_names.runner_label(h1) == f"{HOME} · machine {SHORT}"


def test_the_fleet_named_from_a_workspace(two_trees):
    w = two_trees
    assert fleets.name_for(w["fleet"], "marshellis") == "marshellis-fleet-1"
    assert fleets.name_for(w["fleet"], "connect") == HOME


def _rename(client, tree, name):
    return client.put(f"{FLEETS}trees/{tree.pk}/name", data={"name": name}, content_type="application/json")


def test_the_fleets_owner_renames_it_for_the_tree_and_only_the_name_changes(two_trees):
    w = two_trees
    before = Runner.objects.get(pk=w["m1"].pk).name
    res = _rename(w["org"]["browser"], w["tree"], "marshellis-cloud")
    assert res.status_code == 200, res.content
    assert res.json()["name"] == "marshellis-cloud"
    rows = _runner_rows(w["mo_browser"], "marshellis")
    mine = next(r for r in rows if r["id"] == str(w["m1"].pk))
    assert mine["display_name"] == f"marshellis-cloud · machine {SHORT}"
    assert Runner.objects.get(pk=w["m1"].pk).name == before


def test_only_the_fleets_owner_renames_it(two_trees):
    w = two_trees
    assert _rename(w["mo_browser"], w["tree"], "mine-now").status_code in (403, 404)
    assert _rename(w["cy_browser"], w["tree"], "mine-now").status_code in (403, 404)
    w["tree"].refresh_from_db()
    assert w["tree"].display_name == "marshellis-fleet-1"


@pytest.mark.parametrize("name", [HOME, "Not A Slug", "", "x" * 41])
def test_a_name_that_is_no_slug_or_another_fleets_is_refused(two_trees, name):
    w = two_trees
    assert _rename(w["org"]["browser"], w["tree"], name).status_code == 422
    w["tree"].refresh_from_db()
    assert w["tree"].display_name == "marshellis-fleet-1"


def test_a_tree_row_with_no_name_still_never_reads_as_the_fleet(two_trees):
    w = two_trees
    RunnerFleetTree.objects.filter(pk=w["tree"].pk).update(display_name="")
    m1 = Runner.objects.select_related("fleet", "fleet_tree").get(pk=w["m1"].pk)
    assert HOME not in machine_names.fleet_name(m1)


def test_a_second_member_reads_the_same_name(two_trees, aws):
    w = two_trees
    m2 = _member(w, "i-0fedcba9876543210", w["tree"])
    m2 = Runner.objects.select_related("fleet", "fleet_tree").get(pk=m2.pk)
    assert machine_names.fleet_name(m2) == "marshellis-fleet-1"
