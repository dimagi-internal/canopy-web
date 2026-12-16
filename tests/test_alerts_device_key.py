"""The `device_key_pending` alert source: a runner's device key waits for a person
(a new key, a re-approval) or was replaced by its box re-pairing — one unified alert
per key event, never a mail of `device_key_notify`'s own.
"""
from __future__ import annotations

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client
from django.utils import timezone

from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness.alerts import device_key as src
from apps.harness.models import Runner, RunnerAdmin, RunnerDeviceKey
from apps.push import services as push_services
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db

SOURCE = "apps.harness.alerts.device_key"


def _user(name):
    return get_user_model().objects.create_user(username=name, email=f"{name}@dimagi.com")


def _jwk(key) -> dict:
    from canopy_sdk.keys import header_jwk

    return header_jwk(key)


@pytest.fixture
def box(monkeypatch):
    from apps.tokens.models import PersonalToken

    jj, admin, other = _user("jj"), _user("ad"), _user("other")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    for u, role in ((jj, WorkspaceMembership.OWNER), (admin, WorkspaceMembership.EDITOR),
                    (other, WorkspaceMembership.EDITOR)):
        WorkspaceMembership.objects.create(workspace=ws, user=u, role=role)
    runner = Runner.objects.create(name="haldimagi-mbp", kind=Runner.EMDASH, owner=jj, status=Runner.ONLINE,
                                   workspace=ws, last_heartbeat_at=timezone.now(), capabilities={})
    RunnerAdmin.objects.create(runner=runner, user=admin)
    raw, _ = PersonalToken.create_for_user(user=jj, label="t")
    monkeypatch.setattr(alerts, "SOURCES", [SOURCE])
    monkeypatch.setattr(alerts, "send_to_user", lambda user, title, body, url: False)
    monkeypatch.setattr(push_services, "send_to_user", lambda *a, **k: 1)
    return {"jj": jj, "admin": admin, "other": other, "ws": ws, "runner": runner, "pat": raw}


def _key(runner, status=RunnerDeviceKey.PENDING, jkt="jkt-1"):
    return RunnerDeviceKey.objects.create(runner=runner, kind=RunnerDeviceKey.SOFTWARE, jkt=jkt,
                                          status=status, label="Mac")


def _register(box, key=None):
    key = key or ec.generate_private_key(ec.SECP256R1())
    return Client().post("/api/runner-device-keys/",
                         data={"runner": str(box["runner"].pk), "public_jwk": _jwk(key),
                               "kind": "secure-enclave", "label": "Mac"},
                         content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {box['pat']}")


def test_pending_key_raises_and_approval_resolves(box):
    key = _key(box["runner"])
    t0 = timezone.now()
    (r,) = src.reconcile(t0)
    assert r.subject_key == f"device_key:{key.pk}"
    assert r.workspace == "dimagi"
    assert r.title == "haldimagi-mbp has a new device key waiting for approval"
    assert r.url == f"/settings?device_key={key.pk}#your-runners"
    alerts.tick(t0)
    a = Alert.objects.get(kind=src.KIND)
    assert a.status == Alert.OPEN and a.severity == "blocking"
    owner = src.actions(a, box["jj"])
    assert [x.id for x in owner] == ["approve", "reject"]
    assert owner[0].closes and owner[0].href == r.url
    assert [x.id for x in src.actions(a, box["admin"])] == ["approve", "reject"]
    assert src.actions(a, box["other"]) == []
    key.status = RunnerDeviceKey.ACTIVE
    key.save(update_fields=["status"])
    alerts.tick(t0 + __import__("datetime").timedelta(minutes=1))
    a.refresh_from_db()
    assert a.status == Alert.RESOLVED and a.resolved_reason == Alert.REASON_SOURCE


def test_active_and_revoked_keys_raise_nothing(box):
    _key(box["runner"], status=RunnerDeviceKey.ACTIVE, jkt="a")
    _key(box["runner"], status=RunnerDeviceKey.REVOKED, jkt="b")
    assert src.reconcile(timezone.now()) == []


def test_pending_key_no_longer_mails_directly(box, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        assert _register(box).status_code == 201
    assert mail.outbox == []  # the alert's own blocking notice reaches the approvers
    alerts.tick(timezone.now())
    assert sorted(m.to[0] for m in mail.outbox) == ["ad@dimagi.com", "jj@dimagi.com"]
    assert "waiting for approval" in mail.outbox[0].subject


def _private(box):
    """The runner with no workspace: its alerts live in its owner's (`alerts.home`)."""
    Runner.objects.filter(pk=box["runner"].pk).update(workspace=None)
    box["runner"].refresh_from_db()


def test_a_runner_with_no_workspace_raises_the_alert_in_its_owners_workspace(
        box, django_capture_on_commit_callbacks):
    _private(box)
    with django_capture_on_commit_callbacks(execute=True):
        assert _register(box).status_code == 201
    assert mail.outbox == []  # no mail of its own: the alert is raised at the event
    a = Alert.objects.get(kind=src.KIND)
    assert a.workspace_id == "dimagi" and a.subject_key.startswith("device_key:")
    alerts.tick(timezone.now())
    assert sorted(m.to[0] for m in mail.outbox) == ["ad@dimagi.com", "jj@dimagi.com"]
    assert Alert.objects.filter(kind=src.KIND).count() == 1
    mail.outbox.clear()
    alerts.tick(timezone.now())  # one notice per alert, not per tick
    assert mail.outbox == []
    assert [x.id for x in src.actions(a, box["other"])] == []  # a fellow member sees nothing


def test_a_waiting_key_from_before_the_alert_is_not_raised_from_state(box):
    """Its people were mailed then: reconcile never invents a no-workspace pending key."""
    _private(box)
    _key(box["runner"], jkt="c")
    assert src.reconcile(timezone.now()) == []


def _active(box, jkt="jkt-a"):
    return RunnerDeviceKey.objects.create(runner=box["runner"], kind=RunnerDeviceKey.SOFTWARE, jkt=jkt,
                                          status=RunnerDeviceKey.ACTIVE, approved_at=timezone.now(), label="Mac")


def test_a_new_ecdh_key_raises_a_re_approval_and_approving_it_resolves(box, django_capture_on_commit_callbacks):
    from apps.harness.api_device_keys import set_ecdh

    key = _active(box)
    with django_capture_on_commit_callbacks(execute=True):
        set_ecdh(key, {"kty": "EC"}, "ecdh-thumb-1")
    assert mail.outbox == []
    a = Alert.objects.get(kind=src.KIND)
    assert a.subject_key == f"device_key_reapproval:{key.pk}:ecdh:ecdh-thumb-1"
    assert a.title == "haldimagi-mbp needs re-approving" and "stays online" in a.body
    assert [x.id for x in src.actions(a, box["jj"])] == ["approve", "revoke"]
    alerts.tick(timezone.now())
    assert sorted(m.to[0] for m in mail.outbox) == ["ad@dimagi.com", "jj@dimagi.com"]
    assert "needs re-approving" in mail.outbox[0].subject
    alerts.tick(timezone.now())
    assert Alert.objects.get(pk=a.pk).status == Alert.OPEN  # still waiting: still open
    RunnerDeviceKey.objects.filter(pk=key.pk).update(ecdh_approved_at=timezone.now())
    alerts.tick(timezone.now())
    a.refresh_from_db()
    assert a.status == Alert.RESOLVED and a.resolved_reason == Alert.REASON_SOURCE


def test_a_re_approval_whose_key_is_replaced_again_is_one_new_alert(box, django_capture_on_commit_callbacks):
    from apps.harness.api_device_keys import set_ecdh

    key = _active(box)
    with django_capture_on_commit_callbacks(execute=True):
        set_ecdh(key, {"kty": "EC"}, "ecdh-thumb-1")
    alerts.tick(timezone.now())
    with django_capture_on_commit_callbacks(execute=True):
        set_ecdh(key, {"kty": "EC"}, "ecdh-thumb-2")
    alerts.tick(timezone.now())
    rows = {a.subject_key.rsplit(":", 1)[1]: a.status for a in Alert.objects.filter(kind=src.KIND)}
    assert rows == {"ecdh-thumb-1": Alert.RESOLVED, "ecdh-thumb-2": Alert.OPEN}


def test_a_rekey_raises_one_alert_revoke_closes_it(box, django_capture_on_commit_callbacks):
    from apps.harness import device_key_notify

    key = _active(box)
    with django_capture_on_commit_callbacks(execute=True):
        device_key_notify.notify_rekeyed_on_commit(key, adopted=True)
    a = Alert.objects.get(kind=src.KIND)
    assert a.subject_key == f"device_key_rekeyed:{key.pk}:jkt-a"
    assert a.title == "haldimagi-mbp has a new key" and "own Unix user" in a.body
    assert [x.id for x in src.actions(a, box["admin"])] == ["revoke", "dismiss"]
    alerts.tick(timezone.now())
    assert sorted(m.to[0] for m in mail.outbox) == ["ad@dimagi.com", "jj@dimagi.com"]
    alerts.act(a, box["jj"], "revoke")
    key.refresh_from_db()
    assert key.status == RunnerDeviceKey.REVOKED
    a.refresh_from_db()
    assert a.status == Alert.RESOLVED and a.resolved_reason == Alert.REASON_ACTION


def test_a_dismissed_rekey_stays_dismissed_then_ages_out(box, django_capture_on_commit_callbacks):
    import datetime as dt

    from apps.harness import device_key_notify

    key = _active(box)
    with django_capture_on_commit_callbacks(execute=True):
        device_key_notify.notify_rekeyed(key)
    a = Alert.objects.get(kind=src.KIND)
    alerts.act(a, box["jj"], "dismiss")
    alerts.tick(timezone.now())
    a.refresh_from_db()
    assert a.status == Alert.DISMISSED
    alerts.tick(timezone.now() + src.REKEY_RECENT + dt.timedelta(minutes=1))
    a.refresh_from_db()
    assert a.status == Alert.RESOLVED


def test_reject_revokes_the_pending_key_and_resolves(box):
    key = _key(box["runner"])
    alerts.tick(timezone.now())
    a = Alert.objects.get(kind=src.KIND)
    alerts.act(a, box["jj"], "reject")
    key.refresh_from_db()
    assert key.status == RunnerDeviceKey.REVOKED and key.revoked_by == box["jj"]
    a.refresh_from_db()
    assert a.status == Alert.RESOLVED and a.resolved_reason == Alert.REASON_ACTION
