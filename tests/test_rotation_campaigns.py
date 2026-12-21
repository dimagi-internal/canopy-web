"""Rotation campaigns over vaults (`apps/agents/credentials/rotation_campaigns.py`): one
engine, two modes. `when_ready` rotates a vault once every holder has a key of an allowed
alg; `immediate` requires it at once, refuses new writes under the old key, and leaves out
(drops) the holders with no allowed key — never downgrading them. The test stands in for
the holder's client (browser, keeper); the RSA keys are the zk-v3 vectors'."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import Client
from django.utils import timezone

from apps.agents import alerts_vault_rotation
from apps.agents.credentials import rotation_campaigns as rc
from apps.agents.credentials import vault_keeper, vault_members, zk
from apps.agents.credentials.zk import ZkError
from apps.agents.models import AgentCredential, AgentTask, RotationCampaign, RotationItem, Vault
from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness.models import Runner, RunnerDeviceKey
from apps.passkeys.models import UserVaultKeyset
from apps.system import crypto_coverage
from tests.fixtures.crypto_agility import RSA_DEVICE_JWK, RSA_USER_JWK, I, add_machine, v3, zk_world
from tests.fixtures.vault_zk import ref

pytestmark = pytest.mark.django_db
world = zk_world
RSA, ECDH = "rsa-oaep-4096", "ecdh-es"


# ── the holder's client, stood in for ──────────────────────────────────────────────


def _aid(w) -> str:
    return str(w.agent.pk)


def _w(kind, target, wrap):
    return SimpleNamespace(kind=kind, target=target, wrap=wrap)


def _member(w, vk, kv, *, rsa=False):
    if rsa:
        return _w("member", str(w.user.pk), v3.wrap_vk(vk, RSA_USER_JWK, v3.member_info(_aid(w), kv, str(w.user.pk)),
                                                       os.urandom(12)))
    return _w("member", str(w.user.pk), ref.wrap_ecdh_es(vk, w.member_priv.public_key(),
                                                         ref.member_info(_aid(w), kv, str(w.user.pk)),
                                                         ec.generate_private_key(ec.SECP256R1()), os.urandom(12)))


def _device(w, vk, kv, *, rsa=False, key=None):
    key = key or RunnerDeviceKey.objects.get(pk=w.device.pk)
    if rsa:
        return _w("device", str(key.pk), v3.wrap_vk(vk, RSA_DEVICE_JWK, v3.device_info(_aid(w), kv, key.rsa_kid),
                                                     os.urandom(12)))
    return _w("device", str(key.pk), ref.wrap_ecdh_es(vk, zk.public_key(key.ecdh_public_jwk),
                                                      ref.device_info(_aid(w), kv, key.ecdh_jkt),
                                                      ec.generate_private_key(ec.SECP256R1()), os.urandom(12)))


def _recovery(w, vk, kv):
    return _w("recovery", None, ref.wrap_recovery(vk, _aid(w), kv, os.urandom(32), os.urandom(16), os.urandom(12)))


def _values(w, vk, kv, plain):
    return [SimpleNamespace(name=n, value_zk=ref.encrypt_value(vk, _aid(w), n, kv, v, os.urandom(12)), expect=None)
            for n, v in plain.items()]


PLAIN = {"CANOPY_WEB_PAT": "pat-value", "kindora": "kin-value"}


def _person_rsa(w) -> None:
    ks = UserVaultKeyset.objects.get(user=w.user)
    ks.rsa_public_jwk, ks.rsa_kid = RSA_USER_JWK, I["rsa_user_kid"]
    ks.rsa_binding = v3.rsa_binding(w.member_priv, str(w.user.pk), RSA_USER_JWK)
    ks.save()


def _machine_rsa(w, *, approved=True) -> RunnerDeviceKey:
    dk = RunnerDeviceKey.objects.get(pk=w.device.pk)
    dk.rsa_public_jwk, dk.rsa_kid = RSA_DEVICE_JWK, I["rsa_device_kid"]
    dk.rsa_approved_at = dk.ecdh_approved_at if approved else None
    dk.save()
    return dk


@pytest.fixture
def v(world):
    """eva's vault at kv 1, its key held (P-256) by jj and by `box`, two values stored."""
    w = world
    w.vk = os.urandom(32)
    zk.enable(w.agent, kv=1, wraps=[_member(w, w.vk, 1), _device(w, w.vk, 1), _recovery(w, w.vk, 1)],
              values=[], user=w.user)
    zk.set_values(w.agent, kv=1, values=_values(w, w.vk, 1, PLAIN), user=w.user)
    w.agent.refresh_from_db()
    w.vault = vault_members.vault_for_agent(w.agent)
    get_user_model().objects.filter(pk=w.user.pk).update(is_superuser=True)
    w.user.refresh_from_db()
    return w


def _start(w, mode, **kw):
    return rc.start(reason="move to RSA-4096", mode=mode, scope={"vaults": [str(w.vault.pk)]}, by=w.user, **kw)


def _item(c) -> RotationItem:
    return RotationItem.objects.get(campaign=c)


def _rotate(w, *, member_rsa=True, device_rsa=True, device=True, keeper=False, by=""):
    vk, kv = os.urandom(32), w.agent.zk_kv + 1
    wraps = [_member(w, vk, kv, rsa=member_rsa), _recovery(w, vk, kv)]
    if device:
        wraps.append(_device(w, vk, kv, rsa=device_rsa))
    zk.rotate(w.agent, new_kv=kv, wraps=wraps, values=_values(w, vk, kv, PLAIN), user=w.user, keeper=keeper,
              executed_by=by)
    w.agent.refresh_from_db()
    return vk


# ── starting a campaign ─────────────────────────────────────────────────────────────


def test_a_campaign_needs_a_reason_a_mode_and_a_future_deadline_and_never_overlaps(v):
    with pytest.raises(rc.CampaignError):
        rc.start(reason=" ", mode="when_ready", scope={"vaults": "all"})
    with pytest.raises(rc.CampaignError):
        rc.start(reason="x", mode="later", scope={"vaults": "all"})
    with pytest.raises(rc.CampaignError, match="only a when_ready"):
        _start(v, "immediate", deadline=timezone.now() + dt.timedelta(days=1))
    with pytest.raises(rc.CampaignError, match="past"):
        _start(v, "when_ready", deadline=timezone.now() - dt.timedelta(days=1))
    with pytest.raises(rc.CampaignError, match="non-empty"):
        _start(v, "when_ready", target_policy={"kem": {"person": ["ecdh-es+mlkem1024"]}})
    c = _start(v, "when_ready")
    assert c.target_policy == rc.default_target()
    with pytest.raises(rc.CampaignError) as e:
        _start(v, "immediate")
    assert e.value.status == 409 and e.value.code == "rotation_campaign_overlap"
    rc.cancel(c)
    assert _start(v, "immediate").mode == "immediate"


# ── when_ready ────────────────────────────────────────────────────────────────────────


def test_when_ready_waits_for_every_holder_and_says_why(v):
    c = _start(v, "when_ready")
    item = _item(c)
    assert item.state == "waiting" and not item.required and item.start_version == 1
    why = {d["kind"]: d["reason"] for d in item.lacking}
    assert why == {"member": "no_rsa_key", "device": "no_rsa_key"}
    # The machine's RSA key arrives but waits for approval; the person unlocks.
    _person_rsa(v)
    _machine_rsa(v, approved=False)
    item = rc.assess_vault(item)
    assert [(d["kind"], d["reason"]) for d in item.lacking] == [("device", "rsa_key_not_approved")]
    # Nothing is due yet: the zk state says so, and an ordinary rotation is not a campaign's.
    state = zk.state(v.agent)
    assert state["rotation"]["due"] is False and state["rotation"]["state"] == "waiting"
    _machine_rsa(v)
    item = rc.assess_vault(item)
    assert item.state == "ready" and item.lacking == []
    state = zk.state(v.agent)
    assert state["rotation"]["due"] is True
    # Every row now offers only what the campaign allows.
    assert {tuple(w["kem_algs"]) for w in state["wraps"] if w["kind"] != "recovery"} == {(RSA,)}


def test_a_due_rotation_must_write_only_allowed_algs_and_then_the_vault_keeps_the_floor(v):
    c = _start(v, "when_ready")
    _person_rsa(v)
    _machine_rsa(v)
    rc.check(c)
    with pytest.raises(ZkError) as e:
        _rotate(v, device_rsa=False)  # a P-256 copy for a machine that has an RSA key
    assert e.value.code == "crypto_alg_not_allowed"
    assert v.agent.zk_kv == 1
    _rotate(v, by="browser:jj@dimagi.com")
    item = _item(c)
    assert item.state == "done" and item.done_version == 2 and item.executed_by == "browser:jj@dimagi.com"
    assert Vault.objects.get(pk=v.vault.pk).kem_floor == rc.default_target()["kem"]
    # The old key's copies are gone; every copy of the new one is RSA.
    assert {w.wrap["alg"] for w in v.agent.vault_wraps.exclude(kind="recovery")} == {RSA}
    assert set(v.agent.vault_wraps.values_list("kv", flat=True)) == {2}
    # The post-rotation steps run once it commits (or on the campaign's clock): then it is over.
    assert rc.check(c).status == "finished"


def test_a_when_ready_rotation_cannot_leave_a_ready_holder_out(v):
    c = _start(v, "when_ready")
    _person_rsa(v)
    _machine_rsa(v)
    rc.check(c)
    with pytest.raises(ZkError) as e:
        _rotate(v, device=False)
    assert e.value.code == "zk_rewrap_required"


def test_after_a_rotation_every_secret_is_on_the_reissue_list_and_the_pat_is_rotated(
        v, monkeypatch, django_capture_on_commit_callbacks):
    calls = []
    from apps.agents.credentials import pat_rotation

    def rotate(agent, **kw):
        calls.append((agent.slug, kw["trigger"]))
        return SimpleNamespace(status="pending", PENDING="pending")

    monkeypatch.setattr(pat_rotation, "rotate", rotate)
    monkeypatch.setattr(pat_rotation, "waiting", lambda agent, viewer=None: {"approval_url": "https://c/approvals/9"})
    AgentCredential.objects.filter(agent=v.agent, name="kindora").update(provider="other")
    c = _start(v, "when_ready")
    _person_rsa(v)
    _machine_rsa(v)
    rc.check(c)
    with django_capture_on_commit_callbacks(execute=True):
        _rotate(v)
    item = _item(c)
    assert item.settled
    rows = {r["name"]: r for r in item.reissue}
    # A new login waits for approval: its approval asks for it, not a board task.
    assert rows["CANOPY_WEB_PAT"]["kind"] == "agent_pat" and rows["CANOPY_WEB_PAT"]["status"] == "requested"
    assert "https://c/approvals/9" in rows["CANOPY_WEB_PAT"]["detail"] and not rows["CANOPY_WEB_PAT"]["task"]
    assert calls == [("eva", "campaign")]
    assert rows["kindora"]["kind"] == "secret" and rows["kindora"]["status"] == "todo"
    task = AgentTask.objects.get(key=rows["kindora"]["task"])
    assert "kindora" in task.title and task.assignee_user_id == v.user.pk and task.workspace_id == v.ws.pk


def test_the_deadline_turns_what_is_left_immediate(v):
    c = _start(v, "when_ready", deadline=timezone.now() + dt.timedelta(days=1))
    assert _item(c).state == "waiting"
    rc.check(c, now=timezone.now() + dt.timedelta(days=2))
    item = _item(c)
    c.refresh_from_db()
    assert c.escalated_at is not None and item.required and item.escalated and item.state == "ready"


# ── immediate ──────────────────────────────────────────────────────────────────────────


def test_immediate_refuses_new_values_and_copies_at_the_old_key(v):
    _start(v, "immediate")
    vk = v.vk
    with pytest.raises(ZkError) as e:
        zk.set_values(v.agent, kv=1, values=_values(v, vk, 1, {"new": "x"}), user=v.user)
    assert e.value.code == "vault_rotation_required"
    other, _ = add_machine(v, "cloud-2")
    with pytest.raises(ZkError) as e:
        zk.add_wraps(v.agent, kv=1, wraps=[_device(v, vk, 1, key=other)], user=v.user)
    assert e.value.code == "vault_rotation_required"
    assert zk.state(v.agent)["rotation"]["required"] is True


def test_immediate_drops_who_cannot_follow_records_why_and_tells_the_admins(v, django_capture_on_commit_callbacks):
    c = _start(v, "immediate")
    _person_rsa(v)  # the person can follow; the machine has no RSA key
    item = rc.assess_vault(_item(c))
    assert item.state == "ready" and [d["kind"] for d in item.lacking] == ["device"]
    # The machine gets no copy (its row is blocked: no allowed alg) and the rotation stands.
    state = zk.state(v.agent)
    device_row = next(w for w in state["wraps"] if w["kind"] == "device")
    assert device_row["blocked"] and device_row["kem_algs"] == [RSA]
    with django_capture_on_commit_callbacks(execute=True):
        _rotate(v, device=False)
    item = _item(c)
    assert item.state == "done" and [d["kind"] for d in item.dropped] == ["device"]
    assert item.dropped[0]["reason"] == "no_rsa_key" and "0.2.989" in item.dropped[0]["restore"]
    # The admins are told by ONE unified alert, not an email of the rotation's own.
    alert = Alert.objects.get(kind=alerts_vault_rotation.KIND)
    assert alert.subject_key == f"vault_rotation:{item.pk}" and alert.status == Alert.OPEN
    assert alert.title == "eva's vault: 1 left out of the new key" and alert.severity == Alert.BLOCKING
    assert "To restore:" in alert.body and "0.2.989" in alert.body and "/agents/eva/settings/security" in alert.url
    assert not any("left out of the new key" in m.subject and "Canopy vault" in m.subject for m in mail.outbox)
    assert [a.id for a in alerts.visible_actions(alert, v.user)] == ["give_access", "dismiss"]
    alerts.tick()
    told = [m for m in mail.outbox if m.subject == f"Canopy: {alert.title}"]
    assert [m.to for m in told] == [[v.user.email]]
    # The vault's floor keeps the dropped machine out until it has an RSA key…
    vk3 = os.urandom(32)  # not the key, but the shape is all the gate sees
    with pytest.raises(ZkError) as e:
        zk.add_wraps(v.agent, kv=2, wraps=[_device(v, vk3, 2)], user=v.user)
    assert e.value.code == "crypto_alg_not_allowed"
    # …and lets it back in on RSA once it has one (the restore path), which closes the alert.
    _machine_rsa(v)
    assert zk.add_wraps(v.agent, kv=2, wraps=[_device(v, vk3, 2, rsa=True)], user=v.user) == 1
    alerts.tick()
    alert.refresh_from_db()
    assert alert.status == Alert.RESOLVED and alert.resolved_reason == Alert.REASON_SOURCE


def test_a_dropped_person_who_is_not_an_admin_is_told_once_and_shown_the_way_back(v):
    """The admins hear through the alert's fan-out; a dropped plain member is told once,
    when it is raised, and offered a non-closing link. It closes once they leave."""
    from apps.agents.models import VaultMember
    from apps.workspaces.models import WorkspaceMembership

    kim = get_user_model().objects.create_user(username="kim", email="kim@example.org")
    WorkspaceMembership.objects.create(workspace=v.ws, user=kim, role=WorkspaceMembership.EDITOR)
    VaultMember.objects.create(vault=v.vault, user=kim, role="member")
    UserVaultKeyset.objects.create(user=kim, public_jwk=v3.ec_jwk(ec.generate_private_key(ec.SECP256R1()).public_key()),
                                   seals=[])
    c = _start(v, "immediate")
    item = _item(c)
    item.state, item.settled = RotationItem.DONE, True
    item.dropped = [{"kind": "member", "target": str(kim.pk), "label": kim.email, "reason": "no_rsa_key",
                     "detail": "has no RSA key", "restore": rc.RESTORE["no_rsa_key"]}]
    item.save()
    mail.outbox.clear()

    rc.announce_drops(item)
    alert = Alert.objects.get(kind=alerts_vault_rotation.KIND)
    assert alert.title == "eva's vault: 1 left out of the new key" and kim.email in alert.body
    assert [m.to for m in mail.outbox] == [[kim.email]]
    assert [a.id for a in alerts.visible_actions(alert, kim)] == ["get_back_in"]
    assert [a.id for a in alerts.visible_actions(alert, v.user)] == ["give_access", "dismiss"]

    alerts.tick()  # the fan-out reaches the closers (the admin), not kim a second time
    assert [m.to for m in mail.outbox] == [[kim.email], [v.user.email]]

    alerts.tick()  # still a member, still out: it stays open
    alert.refresh_from_db()
    assert alert.status == Alert.OPEN
    # They leave (the direct row, and the workspace whose editors the agent's link admits).
    VaultMember.objects.filter(vault=v.vault, user=kim).delete()
    WorkspaceMembership.objects.filter(workspace=v.ws, user=kim).delete()
    assert kim.pk not in vault_members.members(v.vault)
    alerts.tick()
    alert.refresh_from_db()
    assert alert.status == Alert.RESOLVED


def test_drops_announced_before_the_alert_existed_are_never_raised(v):
    """Deploy safety: reconcile re-reads only items that already have the alert, so a
    vault whose drops were emailed by the old path is not told a second time."""
    c = _start(v, "immediate")
    _person_rsa(v)
    rc.assess_vault(_item(c))
    _rotate(v, device=False)  # no settle: as if it settled (and emailed) before this deploy
    item = _item(c)
    assert [d["kind"] for d in item.dropped] == ["device"]
    assert alerts_vault_rotation.raise_for(item, v.vault) is not None  # still out, so it would say so
    alerts.tick()
    assert not Alert.objects.filter(kind=alerts_vault_rotation.KIND).exists()


def test_immediate_never_drops_a_holder_who_can_follow(v):
    c = _start(v, "immediate")
    _person_rsa(v)
    _machine_rsa(v)
    rc.assess_vault(_item(c))
    with pytest.raises(ZkError) as e:
        _rotate(v, device=False)
    assert e.value.code == "zk_rewrap_required"


def test_two_clients_racing_make_one_rotation(v):
    c = _start(v, "immediate")
    _person_rsa(v)
    _machine_rsa(v)
    _rotate(v)
    with pytest.raises(ZkError) as e:  # the second client posted kv 2 too
        zk.rotate(v.agent, new_kv=2, wraps=[], values=[], user=v.user)
    assert e.value.code == "zk_kv_mismatch"
    assert _item(c).done_version == 2


def test_cancel_lifts_the_requirement(v):
    c = _start(v, "immediate")
    rc.cancel(c)
    assert zk.set_values(v.agent, kv=1, values=_values(v, v.vk, 1, {"new": "x"}), user=v.user) == ["new"]
    assert zk.state(v.agent)["rotation"] is None


# ── the keeper ─────────────────────────────────────────────────────────────────────────


def test_a_keeper_is_handed_a_due_rotation_with_the_campaigns_algs_and_may_post_it(v):
    c = _start(v, "immediate")
    _person_rsa(v)
    _machine_rsa(v)
    rc.assess_vault(_item(c))
    work = vault_keeper.work(Runner.objects.get(pk=v.runner.pk))
    mine = next(x for x in work if x["agent"] == "eva")
    assert mine["rotate"]["campaign"] == str(c.pk) and mine["rotate"]["required"] is True
    assert {tuple(r["kem_algs"]) for r in mine["rotate"]["wraps"]} == {(RSA,)}
    assert _item(c).state == "rotating" and _item(c).claimed_by == "keeper:box"
    # No fleet withdrawal marked it (`keeper_rotate` is empty): the campaign is enough.
    vk, kv = os.urandom(32), 2
    vault_keeper.rotate(Runner.objects.get(pk=v.runner.pk), v.vault, new_kv=kv,
                        wraps=[_member(v, vk, kv, rsa=True), _device(v, vk, kv, rsa=True)],
                        values=_values(v, vk, kv, PLAIN), pins="")
    item = _item(c)
    assert item.state == "done" and item.executed_by == "keeper:box"


def test_a_keeper_reports_a_rotation_it_could_not_do(v):
    c = _start(v, "immediate")
    runner = Runner.objects.get(pk=v.runner.pk)
    vault_keeper.work(runner)
    vault_keeper.report_rotation(runner, _item(c).pk, ok=False, detail="a value is still sealed")
    item = _item(c)
    assert item.state == "failed" and "still sealed" in item.error
    other = Runner.objects.create(name="other", kind=Runner.CLOUD, owner=v.user, workspace=v.ws)
    with pytest.raises(ZkError):
        vault_keeper.report_rotation(other, item.pk, ok=False, detail="x")


# ── the API, the command, the report ──────────────────────────────────────────────────


def test_the_api_is_a_superusers_and_reports_progress(v):
    body = {"reason": "a laptop was stolen", "mode": "immediate", "scope": {"vaults": [str(v.vault.pk)]},
            "target_policy": "current"}
    stranger = get_user_model().objects.create_user(username="x", email="x@dimagi.com")
    c2 = Client()
    c2.force_login(stranger)
    assert c2.post("/api/crypto/rotation-campaigns", body, content_type="application/json").status_code == 403
    res = v.client.post("/api/crypto/rotation-campaigns", body, content_type="application/json")
    assert res.status_code == 201, res.content
    out = res.json()
    # The policy in force (a rotation for another reason) still allows P-256: nobody lacks anything.
    assert out["target_policy"]["kem"]["person"] == [RSA, ECDH]
    assert out["progress"]["total"] == 1 and out["progress"]["ready"] == 1
    got = v.client.get(f"/api/crypto/rotation-campaigns/{out['id']}").json()
    assert got["entries"][0]["label"] == "eva" and got["entries"][0]["required"] is True
    assert v.client.post(f"/api/crypto/rotation-campaigns/{out['id']}/check").status_code == 200
    assert v.client.post("/api/crypto/rotation-campaigns", body,
                         content_type="application/json").json()["error"] == "rotation_campaign_overlap"
    # A holder's browser reports on the item it was told to rotate.
    item = got["entries"][0]["id"]
    assert v.client.post(f"/api/crypto/rotation-entries/{item}/report", {"outcome": "started"},
                         content_type="application/json").status_code == 204
    assert RotationItem.objects.get(pk=item).state == "rotating"
    assert c2.post(f"/api/crypto/rotation-entries/{item}/report", {"outcome": "failed"},
                   content_type="application/json").status_code == 403
    cancelled = v.client.post(f"/api/crypto/rotation-campaigns/{out['id']}/cancel").json()
    assert cancelled["status"] == "cancelled"
    assert len(v.client.get("/api/crypto/rotation-campaigns").json()) == 1


def test_the_command_starts_and_reads_a_campaign(v):
    out = io.StringIO()
    call_command("rotation_campaign", "start", "--reason", "rsa", "--mode", "when_ready",
                 "--vault", str(v.vault.pk), "--by", v.user.email, stdout=out)
    started = json.loads(out.getvalue())
    assert started["mode"] == "when_ready" and started["progress"]["waiting"] == 1
    out = io.StringIO()
    call_command("rotation_campaign", "status", started["id"], "--entries", stdout=out)
    assert json.loads(out.getvalue())["entries"][0]["lacking"]
    assert RotationCampaign.objects.get(pk=started["id"]).created_by == v.user


def test_coverage_reports_campaigns_and_the_downgrade_guards_condition(v):
    _start(v, "when_ready")
    Runner.objects.filter(pk=v.runner.pk).update(health={"canopy_version": "0.2.988"},
                                                 last_heartbeat_at=timezone.now())
    out = crypto_coverage.report()
    assert out["campaigns"]["active"][0]["progress"]["waiting"] == 1
    guard = out["downgrade_guard"]
    assert guard["ready"] is False and guard["behind"][0]["canopy_version"] == "0.2.988"
    Runner.objects.filter(pk=v.runner.pk).update(health={"canopy_version": "0.2.990"})
    assert rc.downgrade_readiness()["ready"] is True
    # A box that beats today but last REPORTED its version weeks ago is "version unknown", not
    # "behind": the number shown is a stale snapshot.
    old = (timezone.now() - dt.timedelta(days=15)).isoformat()
    Runner.objects.filter(pk=v.runner.pk).update(health={"canopy_version": "0.2.931", "received_at": old})
    row = rc.downgrade_readiness()["behind"][0]
    assert row["reported_at"] == old and row["note"].startswith("version unknown: its health report is 15 days old")
    Runner.objects.filter(pk=v.runner.pk).update(
        health={"canopy_version": "0.2.931", "received_at": timezone.now().isoformat()})
    row = rc.downgrade_readiness()["behind"][0]
    assert row["note"].startswith("runs canopy 0.2.931, needs") and row["state"] == "behind"
    # Each row names the box's owner: the one who can run `canopy update` on it.
    owner = Runner.objects.select_related("owner").get(pk=v.runner.pk).owner
    assert (row["owner_email"], row["owner_name"]) == (owner.email, owner.get_full_name().strip())
    # A runner that says which plugin it has but no CLI answered keeps no vault keys: listed
    # apart, not behind, and not told that `canopy update` fixes it.
    Runner.objects.filter(pk=v.runner.pk).update(
        health={"canopy_plugin_version": "0.2.1021", "received_at": timezone.now().isoformat()})
    out = rc.downgrade_readiness()
    assert out["ready"] is True and out["behind"] == [] and out["current"] == out["runners"] - 1
    assert out["no_cli"][0]["state"] == "no_cli" and "no canopy CLI" in out["no_cli"][0]["note"]
    # One too old to report even its plugin is still behind.
    Runner.objects.filter(pk=v.runner.pk).update(health={"received_at": timezone.now().isoformat()})
    assert rc.downgrade_readiness()["behind"][0]["note"].startswith("reports no canopy version")
    # A runner gone for weeks is not an active one.
    Runner.objects.filter(pk=v.runner.pk).update(health={}, last_heartbeat_at=timezone.now() - dt.timedelta(days=30))
    assert rc.downgrade_readiness() == {**rc.downgrade_readiness(), "runners": 0, "ready": True}



def test_after_a_drop_canopy_webs_own_seals_leave_the_dropped_holder_out_too(v):
    from apps.agents.credentials import zk_seal

    c = _start(v, "immediate")
    _person_rsa(v)
    rc.assess_vault(_item(c))
    _rotate(v, device=False)
    assert _item(c).state == "done"
    # A server-minted value (a rotated PAT, a Gmail token) is sealed to the person, not the
    # machine the campaign dropped: the floor holds for every new write, not only for copies.
    sealed = zk_seal.seal_for_agent(v.agent, "gog-token", "x")
    assert {kind for kind, _target, _alg in zk_seal.sealed_entries(sealed)} == {"member"}
    # …and a client sealing to it on P-256 (a secret request's answer) is refused.
    dk = RunnerDeviceKey.objects.get(pk=v.device.pk)
    p256 = zk_seal.seal_to("x", agent_id=_aid(v), name="n", kv=2,
                           recipients=[("device", dk.ecdh_jkt, dk.ecdh_public_jwk)])
    with pytest.raises(ZkError) as e:
        zk.set_values(v.agent, kv=2, values=[SimpleNamespace(name="n", value_zk=p256, expect=None)], user=v.user,
                      take_sealed=True)
    assert e.value.code == "crypto_alg_not_allowed"


def test_live_items_reads_many_vaults_once_with_live_items_answer(v, django_assert_num_queries):
    """A keeper's poll reads every vault's live item at once; the answer is `live_item`'s."""
    assert rc.live_items([v.vault]) == {}  # no campaign named: no query, nothing live
    c = _start(v, "when_ready")
    v.vault.refresh_from_db()
    with django_assert_num_queries(1):
        got = rc.live_items([v.vault, None])
    assert got == {v.vault.pk: rc.live_item(vault=v.vault)} and got[v.vault.pk].campaign_id == c.pk
