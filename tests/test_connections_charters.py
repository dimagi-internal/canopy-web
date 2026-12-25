"""Fleet charters in a connection's signed statement (`charters`): a fleet the owner approved for
the organisation reaches every agent of it the statement lends the connection to, with no
per-agent machine step (docs/architecture/vault-connections-sealing.md § How a connection is shared, read and revoked).

The rules these hold:
- a machine counts through a charter only when the charter is IN the stored, owner-signed
  statement, verifies under the owner's key (the one the envelope names), is live, and is for
  the agent's organisation;
- a charter canopy-web knows of but the statement does not carry, a forged one, a withdrawn one,
  or one for another organisation admits nothing;
- removing an agent (`ConnectionGrantRemoval`) still wins (what a viewer outside a team sees is
  `sharing._unreachable`'s, unchanged, and pinned by the team-share tests);
- a share carrying charters is refused unless each is the signer's own, live and for the app's
  organisation; a machine whose canopy cannot read them blocks nothing: it stays sealed to and
  allowed, is named (`needs_update`), is told to update when it asks, and reads it once updated;
- ending a charter prunes the fleet's machines out of the connections that carried it;
- `unreachable` says `share_again` while a charter the owner could sign in would reach an agent.
"""
from __future__ import annotations

import uuid

import pytest

from apps.agents.models import Agent, AgentAdmin
from apps.connections import recipients as rcpt
from apps.connections import sharing, tokens
from apps.connections.models import Connection, ConnectionGrant
from apps.harness import canopy_release, fleet_charters
from apps.harness.models import FleetCharter, Runner, RunnerAccountList, RunnerAssignment, RunnerFleet
from apps.workspaces.models import Workspace
from tests.fixtures.built_once import built_once
from tests.fixtures.connections import ShareWorld, browser_share, refused, vault_key
from tests.fixtures.vault_zk import ref as zk_ref

pytestmark = pytest.mark.django_db

NEW_CLI = {"canopy_version": canopy_release.CONNECTION_CHARTERS_MIN_CLI}


def _charter(world, key, *, signer=None, priv=None, tree_root="w", live=True) -> dict:
    """A charter of machine `key`'s ECDH key for `tree_root`, signed by `signer` (default the owner,
    jj) and stored on canopy-web as `fleet_charters.sign` would; returns it in a statement's shape."""
    signer, priv = signer or world.person, priv or world.person_priv
    n = uuid.uuid4().hex[:10]
    alist = RunnerAccountList.objects.create(name=f"s-{n}", workspace=world.ws, owner=world.op)
    fleet = RunnerFleet.objects.create(
        name=f"f-{n}", workspace=world.ws, owner=world.op, role_arn="arn:aws:iam::123456789012:role/f",
        role_jkt=f"r-{n}", ecdh_public_jwk=key.ecdh_public_jwk, region="us-east-1", group_name="g",
        account_list=alist, status=RunnerFleet.ACTIVE)
    fields = {"tree_root": tree_root, "fleet_id": str(fleet.pk), "ecdh_jkt": key.ecdh_jkt,
              "aws_account": "123456789012", "role_arn": fleet.role_arn, "owner": "op@dimagi.com",
              "issued_at": "2026-12-19T10:00:00Z"}
    sig = zk_ref.b64u(_p1363(priv, fleet_charters.msg(**fields)))
    by_jkt = zk_ref.jkt(priv.public_key())
    if live:
        FleetCharter.objects.create(fleet=fleet, tree_root=tree_root, ecdh_jkt=key.ecdh_jkt,
                                    aws_account=fields["aws_account"], role_arn=fields["role_arn"],
                                    owner_email=fields["owner"], issued_at=fields["issued_at"], signer=signer,
                                    signer_jkt=by_jkt, sig=sig)
    return {**fields, "by_jkt": by_jkt, "sig": sig}


def _p1363(priv, msg: str) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    r, s = decode_dss_signature(priv.sign(msg.encode(), ec.ECDSA(hashes.SHA256())))
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


@built_once
def world():
    """ShareWorld plus a fleet machine that runs echo, which nobody vouched for, and every runner on
    a canopy that reads charters."""
    w = ShareWorld()
    w.fleet_box, _, _ = w._box("fleet-1-i-0abc", Runner.CLOUD, w.op, w.echo, endorsed=False)
    Runner.objects.update(health=NEW_CLI)
    return w


def jkts(conn, st=None) -> set[str]:
    return {t for kind, t, _ in rcpt.recipients(conn, st) if kind == "device"}


def _stored(conn, **st):
    Connection.objects.filter(pk=conn.pk).update(statement={**conn.statement, **st})
    conn.refresh_from_db()
    return conn


def test_a_charter_in_the_signed_statement_reaches_the_fleet_machine(world):
    charter = _charter(world, world.fleet_box)
    conn = world.shared(world.persons(), agents=[world.echo])
    assert world.fleet_box.ecdh_jkt not in jkts(conn)
    assert rcpt.unreachable(conn) == []  # echo-cloud is vouched
    conn = world.shared(conn, agents=[world.echo], charters=[charter])
    assert world.fleet_box.ecdh_jkt in jkts(conn)
    # Sealed like a vouched machine, so a turn there gets it.
    assert ("device", world.fleet_box.ecdh_jkt) in rcpt.targets(rcpt.recipients(conn))
    assert tokens.material_fields(conn, world.fleet_box)["withdrawn_charters"] == []


def test_a_charter_not_in_the_statement_is_ignored(world):
    _charter(world, world.fleet_box)  # live on canopy-web, never signed into this statement
    conn = world.shared(world.persons(), agents=[world.echo])
    assert world.fleet_box.ecdh_jkt not in jkts(conn)


def test_a_forged_charter_is_ignored(world):
    charter = _charter(world, world.fleet_box)
    conn = world.shared(world.persons(), agents=[world.echo], charters=[charter])
    forged = {**charter, "tree_root": "elsewhere"}  # the signature no longer covers it
    assert world.fleet_box.ecdh_jkt not in jkts(conn, {**conn.statement, "charters": [forged]})
    stranger = vault_key(world.op)
    by_other = _charter(world, world.fleet_box, signer=world.op, priv=stranger)
    assert world.fleet_box.ecdh_jkt not in jkts(conn, {**conn.statement, "charters": [by_other]})


def test_a_withdrawn_charter_is_ignored_and_the_fleet_is_pruned(world):
    charter = _charter(world, world.fleet_box)
    conn = world.shared(world.persons(), agents=[world.echo], charters=[charter])
    assert world.fleet_box.ecdh_jkt in {k.ecdh_jkt for k in rcpt.holders(conn)}
    row = FleetCharter.objects.get(sig=charter["sig"])
    with pytest.MonkeyPatch.context() as m:
        m.setattr("django.db.transaction.on_commit", lambda fn, *a, **k: fn())
        fleet_charters.withdraw(row, by=world.person, why="test")
    conn.refresh_from_db()
    assert world.fleet_box.ecdh_jkt not in jkts(conn)
    assert world.fleet_box.ecdh_jkt not in {k.ecdh_jkt for k in rcpt.holders(conn)}
    assert tokens.material_fields(conn, world.echo_box)["withdrawn_charters"] == [charter["sig"]]
    # Withdrawn: a box would not accept its writes either.
    assert not rcpt.statement_charters(conn, live_only=False)


def test_an_agent_outside_the_charters_organisation_is_not_covered(world):
    other = Workspace.objects.create(slug="other-org", display_name="Other", created_by=world.person)
    charter = _charter(world, world.fleet_box, tree_root="other-org")
    conn = world.shared(world.persons(), agents=[world.echo])
    assert other.slug != "w"
    assert world.fleet_box.ecdh_jkt not in jkts(conn, {**conn.statement, "charters": [charter]})
    refused(conn, world.person, "bad_charter",
            **browser_share(conn, world.person, world.person_priv, agents=[world.echo], charters=[charter]))


def test_removing_the_agent_still_wins(world):
    charter = _charter(world, world.fleet_box)
    conn = world.shared(world.persons(), agents=[world.echo], charters=[charter])
    sharing.remove_agent(conn, user=world.person, slug="echo")
    conn.refresh_from_db()
    assert world.fleet_box.ecdh_jkt not in jkts(conn)
    assert rcpt.unreachable(conn) == []
    assert not ConnectionGrant.objects.filter(connection=conn, agent=world.echo).exists()


def _old_and_asleep(name: str, version: str | None = "0.2.1025"):
    """`name`'s runner on a canopy too old for charters (None: one that reports no version), unheard
    for days, as a laptop that is closed for a week is."""
    from datetime import timedelta

    from django.utils import timezone
    Runner.objects.filter(name=name).update(health={"canopy_version": version} if version else {},
                                            last_heartbeat_at=timezone.now() - timedelta(days=5))


def test_an_old_or_offline_holder_blocks_no_share_and_keeps_its_place(world):
    """A machine on an older canopy, offline for days, does not stop the owner signing a charter in:
    the share goes ahead, it stays sealed to and allowed, and it is named as needing an update."""
    charter = _charter(world, world.fleet_box)
    conn = world.shared(world.persons(), agents=[world.echo])
    _old_and_asleep("echo-cloud")
    assert rcpt.needs_update(conn) == []  # nothing carries a charter yet
    [before] = rcpt.needs_update(conn, chartering=True)
    assert (before["runner"], before["version"], before["offline"]) == ("echo-cloud", "0.2.1025", True)
    conn = world.shared(conn, agents=[world.echo], charters=[charter])
    assert {world.fleet_box.ecdh_jkt, world.echo_box.ecdh_jkt} <= jkts(conn)
    assert {world.fleet_box.ecdh_jkt, world.echo_box.ecdh_jkt} <= {k.ecdh_jkt for k in rcpt.holders(conn)}
    assert [n["runner"] for n in rcpt.needs_update(conn)] == ["echo-cloud"]
    assert [n["runner"] for n in sharing.share_state(conn, world.person)["needs_update"]] == ["echo-cloud"]


def test_a_retired_machine_is_never_said_to_need_an_update(world):
    """A replaced machine will never update: naming it only buries the ones that will."""
    charter = _charter(world, world.fleet_box)
    conn = world.shared(world.persons(), agents=[world.echo], charters=[charter])
    _old_and_asleep("echo-cloud")
    assert [n["runner"] for n in rcpt.needs_update(conn)] == ["echo-cloud"]
    Runner.objects.filter(name="echo-cloud").update(status=Runner.RETIRED)
    assert "echo-cloud" in {k.runner.name for k in rcpt.holders(conn)}
    assert rcpt.needs_update(conn) == []


def test_a_replaced_fleet_machine_is_not_listed_as_holding_it(world):
    from apps.connections.api import _holders

    conn = world.shared(world.persons(), agents=[world.echo], charters=[_charter(world, world.fleet_box)])
    box = world.fleet_box.runner
    Runner.objects.filter(pk=box.pk).update(fleet=RunnerFleet.objects.get())
    assert box.name in _holders(conn)
    Runner.objects.filter(pk=box.pk).update(status=Runner.RETIRED)
    assert box.name not in _holders(conn)


def test_a_machine_too_old_for_charters_is_told_to_update_and_reads_it_once_it_has(world):
    from apps.connections import keeper
    from apps.connections.wire import WireError
    from apps.harness.models import RunnerDeviceKey

    charter = _charter(world, world.fleet_box)
    conn = world.shared(world.persons(), agents=[world.echo])
    _old_and_asleep("echo-cloud")
    # Sealed to echo-cloud alone: the fleet machine waits for a keeper's re-seal.
    echo = RunnerDeviceKey.objects.select_related("runner").get(pk=world.echo_box.pk)
    conn = world.shared(conn, agents=[world.echo], charters=[charter],
                        to=[("device", echo.ecdh_jkt, echo.ecdh_public_jwk)])
    with pytest.raises(WireError) as e:
        tokens.refuse_too_old(conn, echo)
    assert (e.value.status, e.value.code) == (409, "needs_update")
    assert "echo-cloud runs canopy 0.2.1025" in e.value.detail and "Nothing is lost" in e.value.detail
    with pytest.raises(WireError):
        tokens.refuse_too_old(conn, echo, "canopy-cli/0.2.1025")
    # Updated: the request names the new canopy before any health report does, and it reads the same statement.
    tokens.refuse_too_old(conn, echo, f"canopy-cli/{canopy_release.CONNECTION_CHARTERS_MIN_CLI}")
    # An old keeper gets no re-seal it would refuse; once updated it does.
    assert [w["waiting"] for w in keeper.work(echo.runner) if w["id"] == conn.pk] == []
    Runner.objects.filter(pk=echo.runner_id).update(health=NEW_CLI)
    echo.runner.refresh_from_db()
    assert [w["waiting"] for w in keeper.work(echo.runner) if w["id"] == conn.pk] == [[world.fleet_box.ecdh_jkt]]


def test_unreachable_offers_share_again_while_an_old_offline_laptop_holds_it(world):
    """One sleeping laptop on an old canopy (or one that never reported a version) does not take the
    passkey path away from the online fleet."""
    nova = Agent.objects.create(slug="nova", name="Nova", workspace=world.ws, owner=world.person)
    AgentAdmin.objects.create(agent=nova, user=world.op)
    RunnerAssignment.objects.create(agent=nova, runner=world.fleet_box.runner, rank=0)
    conn = world.shared(world.persons(), agents=[nova, world.echo], my_computers=[world.computer.ecdh_jkt])
    _charter(world, world.fleet_box)
    _old_and_asleep("jj-computer", version=None)
    _old_and_asleep("echo-cloud")
    assert rcpt.unreachable(conn) == [{"agent": "nova", "reason": "share_again"}]


def test_a_withdrawn_or_someone_elses_charter_is_refused_at_share(world):
    conn = world.shared(world.persons(), agents=[world.echo])
    unknown = _charter(world, world.fleet_box, live=False)
    refused(conn, world.person, "bad_charter",
            **browser_share(conn, world.person, world.person_priv, agents=[world.echo], charters=[unknown]))
    theirs = _charter(world, world.fleet_box, signer=world.ada, priv=world.ada_priv)
    refused(conn, world.person, "bad_charter",
            **browser_share(conn, world.person, world.person_priv, agents=[world.echo], charters=[theirs]))


def test_unreachable_says_share_again_while_a_signable_charter_would_reach_the_agent(world):
    # A fleet machine that alone runs a new agent of the organisation.
    nova = Agent.objects.create(slug="nova", name="Nova", workspace=world.ws, owner=world.person)
    AgentAdmin.objects.create(agent=nova, user=world.op)  # the fleet's owner may hold it
    RunnerAssignment.objects.create(agent=nova, runner=world.fleet_box.runner, rank=0)
    conn = world.shared(world.persons(), agents=[nova])
    assert rcpt.unreachable(conn) == [{"agent": "nova", "reason": "unvouched"}]
    charter = _charter(world, world.fleet_box)
    assert rcpt.unreachable(conn) == [{"agent": "nova", "reason": "share_again"}]
    state = sharing.share_state(conn, world.person)
    assert [c["sig"] for c in state["my_charters"]] == [charter["sig"]]
    rows = [c for c in state["candidates"] if c["target"] == world.fleet_box.ecdh_jkt]
    assert rows and all(c["chartered"] for c in rows if c["agent_id"] == str(nova.pk))
    assert any(c["agent_id"] == str(nova.pk) for c in rows)
    conn = world.shared(conn, agents=[nova], charters=[charter])
    assert rcpt.unreachable(conn) == []


def test_an_old_statement_reads_as_before(world):
    conn = world.shared(world.persons(), agents=[world.echo])
    _charter(world, world.fleet_box)
    assert "charters" not in conn.statement
    assert rcpt.statement_charters(conn) == {}
    assert jkts(conn) == {world.echo_box.ecdh_jkt}
    # Its material is what older CLIs read: no `withdrawn_charters` member.
    assert "withdrawn_charters" not in tokens.material_fields(conn, world.echo_box)



def test_share_state_offers_vault_setup_only_where_the_signer_opens_every_secret(world, monkeypatch):
    from apps.agents.credentials import zk, zk_seal
    from apps.agents.models import AgentCredential
    from apps.passkeys.models import UserVaultKeyset

    ks = UserVaultKeyset.objects.get(user=world.person)
    me = ("member", str(world.person.pk), ks.public_jwk)
    AgentCredential.objects.create(agent=world.echo, name="CANOPY_WEB_PAT", kv=0, value_zk=zk_seal.seal_to(
        "s3cret", agent_id=world.echo.pk, name="CANOPY_WEB_PAT", kv=0, recipients=[me]))
    conn = world.shared(world.persons(), agents=[world.echo])
    monkeypatch.setattr(zk, "has_recovery_seal", lambda uid: True)
    assert sharing.share_state(conn, world.person)["vault_setup"] == ["echo"]
    # Without a recovery code of their own, no code can be shown mid-touch: not offered.
    monkeypatch.setattr(zk, "has_recovery_seal", lambda uid: False)
    assert sharing.share_state(conn, world.person)["vault_setup"] == []
    monkeypatch.setattr(zk, "has_recovery_seal", lambda uid: True)
    # A secret sealed to someone else: only they can make the key.
    ada = ("member", str(world.ada.pk), UserVaultKeyset.objects.get(user=world.ada).public_jwk)
    AgentCredential.objects.create(agent=world.echo, name="OTHER", kv=0, value_zk=zk_seal.seal_to(
        "x", agent_id=world.echo.pk, name="OTHER", kv=0, recipients=[ada]))
    assert sharing.share_state(conn, world.person)["vault_setup"] == []


def test_a_fleet_machine_that_wrote_the_envelope_stays_provable_under_its_charter(world):
    charter = _charter(world, world.fleet_box)
    conn = world.shared(world.persons(), agents=[world.echo], charters=[charter])
    by = {"by": {"kind": "device", "target": world.fleet_box.ecdh_jkt}}
    assert rcpt._writer_provable(conn, by)
    assert not rcpt._writer_provable(_stored(conn, charters=[]), by)


def test_vault_setup_never_offers_an_agent_the_share_does_not_lend_to(world, monkeypatch):
    """A share makes a first vault key only for the agents it lends to, never for every agent the
    signer administers: each vault key made pulls every member of that vault into waiting."""
    from apps.agents.credentials import zk, zk_seal
    from apps.agents.models import AgentCredential
    from apps.passkeys.models import UserVaultKeyset

    ks = UserVaultKeyset.objects.get(user=world.person)
    me = ("member", str(world.person.pk), ks.public_jwk)
    bystander = Agent.objects.create(slug="bystander", name="Bystander", workspace=world.ws, owner=world.person)
    for agent in (world.echo, bystander):
        AgentCredential.objects.create(agent=agent, name="CANOPY_WEB_PAT", kv=0, value_zk=zk_seal.seal_to(
            "s3cret", agent_id=agent.pk, name="CANOPY_WEB_PAT", kv=0, recipients=[me]))
    monkeypatch.setattr(zk, "has_recovery_seal", lambda uid: True)
    conn = world.shared(world.persons(), agents=[world.echo])
    state = sharing.share_state(conn, world.person)
    assert state["vault_setup"] == ["echo"]
    assert sharing.vault_setup(conn, world.person) == ["echo"]


def test_vault_setup_on_add_names_the_offered_agents_an_add_would_set_up(world, monkeypatch):
    """The page names, before the passkey, every vault an add would set up: an offered agent the share
    does not lend to yet, with no vault key, that the signer may make one for. A lent one is `vault_setup`."""
    from apps.agents.credentials import zk, zk_seal
    from apps.agents.models import AgentCredential
    from apps.passkeys.models import UserVaultKeyset

    ks = UserVaultKeyset.objects.get(user=world.person)
    me = ("member", str(world.person.pk), ks.public_jwk)
    bystander = Agent.objects.create(slug="bystander", name="Bystander", workspace=world.ws, owner=world.person)
    for agent in (world.echo, bystander):
        AgentCredential.objects.create(agent=agent, name="CANOPY_WEB_PAT", kv=0, value_zk=zk_seal.seal_to(
            "s3cret", agent_id=agent.pk, name="CANOPY_WEB_PAT", kv=0, recipients=[me]))
    monkeypatch.setattr(zk, "has_recovery_seal", lambda uid: True)
    conn = world.shared(world.persons(), agents=[world.echo])
    agents = sharing._choosable(conn, world.person)
    offered = {a.slug for a in agents}
    assert sharing.vault_setup(conn, world.person) == ["echo"]
    assert sharing.vault_setup_on_add(conn, world.person, agents) == (["bystander"] if "bystander" in offered else [])
    # An agent with a vault key already gets none.
    Agent.objects.filter(pk=bystander.pk).update(zk_kv=1)
    assert sharing.vault_setup_on_add(conn, world.person, sharing._choosable(conn, world.person)) == []
