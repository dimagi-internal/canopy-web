"""A runner behind what shipped says so: how far, since when, and an alert when it lasts.

A fleet spare woke nine days behind and took sessions; a laptop sat on an old canopy
release for weeks. Nothing said either. `runner_behind.signal` is the one account the
runner page, the runners table and the `runner_behind` alert read; a Refresh that
bootstrapped while its runner code is still on its way reads `updating`, not `done`.
"""
from __future__ import annotations

import time
from datetime import timedelta

import pytest
from django.core import mail
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness import canopy_release, runner_behind, runner_refresh
from apps.harness.alerts import runner_behind as src
from apps.harness.models import Runner
from apps.harness.topology import behind_parts
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db

DAY = 86400
SHIPPED_AT = 1_790_000_000


class _Resp:
    status_code = 200

    def __init__(self, version):
        self._v = version

    def json(self):
        return {"name": "canopy", "version": self._v}


@pytest.fixture
def release(monkeypatch):
    def _set(version: str):
        cache.delete(canopy_release.CACHE_KEY)
        monkeypatch.setattr(canopy_release, "_raw_get", lambda url: _Resp(version))
    return _set


def _health(cli: str, *, booted: float = 1.0) -> dict:
    return {"checks": [{"name": "canopy.cli", "status": "ok", "detail": f"canopy {cli}"}],
            "checked_at": time.time(), "bootstrapped_at": booted, "canopy_version": cli}


@pytest.fixture
def box(django_user_model, settings, release, monkeypatch):
    settings.RUNNER_CLOUD_CODE_SHA = "b" * 40
    settings.RUNNER_CLOUD_CODE_COMMITTED_AT = SHIPPED_AT
    settings.RUNNER_CODE_SHA = "b" * 40
    settings.RUNNER_CODE_COMMITTED_AT = SHIPPED_AT
    release("0.2.1010")
    jj = django_user_model.objects.create_user(username="jj", email="jj@dimagi.com", password="x",
                                               first_name="Jonathan", last_name="Jackson")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    r = Runner.objects.create(name="cloud-ec2-live", kind=Runner.CLOUD, owner=jj, workspace=ws,
                              status=Runner.ONLINE, last_heartbeat_at=timezone.now(), code_version="0.4.0",
                              code_sha="b" * 40, code_committed_at=SHIPPED_AT)
    c = Client()
    c.force_login(jj)
    monkeypatch.setattr(alerts, "SOURCES", ["apps.harness.alerts.runner_behind"])
    monkeypatch.setattr(alerts, "send_to_user", lambda *a, **k: True)
    monkeypatch.setattr("apps.harness.runner_refresh.send_to_user", lambda *a, **k: True)
    return {"jj": jj, "runner": r, "client": c}


def _beat(box, **body):
    body.setdefault("code_version", "0.4.0")
    body.setdefault("code_sha", "b" * 40)
    body.setdefault("code_committed_at", SHIPPED_AT)
    resp = box["client"].post(f"/api/harness/runners/{box['runner'].id}/heartbeat",
                              data={"active_turn_ids": [], **body}, content_type="application/json")
    assert resp.status_code == 200, resp.content
    box["runner"].refresh_from_db()
    return resp.json()


# --- the signal --------------------------------------------------------------

def test_a_current_box_is_not_behind(box):
    _beat(box, health=_health("0.2.1010"))
    assert runner_behind.signal(box["runner"]) is None
    assert box["runner"].code_behind_since is None and box["runner"].canopy_behind_since is None


def test_behind_on_code_counts_days_and_on_canopy_counts_releases(box):
    out = _beat(box, code_sha="a" * 40, code_committed_at=SHIPPED_AT - 9 * DAY, health=_health("0.2.931"))
    behind = out["behind"]
    parts = {p["name"]: p for p in behind["parts"]}
    assert parts["runner code"]["days"] == 9 and parts["runner code"]["how_far"] == "9 days"
    assert parts["canopy CLI"]["releases"] == 79 and parts["canopy CLI"]["how_far"] == "79 releases"
    assert parts["canopy CLI"]["have"] == "0.2.931" and parts["canopy CLI"]["want"] == "0.2.1010"
    assert parts["runner code"]["since"] and parts["canopy CLI"]["since"] and behind["since"]
    assert "runner code aaaaaaaaa → bbbbbbbbb (9 days behind)" in behind["summary"]


def test_ahead_of_what_shipped_or_unknown_is_not_behind(box, release):
    _beat(box, code_sha="c" * 40, code_committed_at=SHIPPED_AT + DAY, health=_health("0.2.2000"))
    assert runner_behind.signal(box["runner"]) is None
    release("")  # the release cannot be read: unknown, never behind
    _beat(box, code_sha="", health=_health("0.2.1"))
    assert runner_behind.signal(box["runner"]) is None


def test_the_stamp_holds_across_beats_and_clears_on_catching_up(box, release):
    _beat(box, health=_health("0.2.931"))
    first = box["runner"].canopy_behind_since
    assert first is not None
    _beat(box, health=_health("0.2.931"))
    assert box["runner"].canopy_behind_since == first
    release("")  # an unreadable release does not reset how long it has been behind
    _beat(box, health=_health("0.2.931"))
    assert box["runner"].canopy_behind_since == first
    release("0.2.1010")
    _beat(box, health=_health("0.2.1010"))
    assert box["runner"].canopy_behind_since is None


def test_the_runners_table_carries_it(box):
    _beat(box, code_sha="a" * 40, code_committed_at=SHIPPED_AT - 2 * DAY, health=_health("0.2.1010"))
    (part,) = behind_parts(box["runner"])
    assert part["name"] == "runner code" and part["how_far"] == "2 days" and part["since"]


# --- the alert ---------------------------------------------------------------

def _since(box, **ago):
    Runner.objects.filter(pk=box["runner"].pk).update(canopy_behind_since=timezone.now() - timedelta(**ago))
    box["runner"].refresh_from_db()


def test_a_cloud_box_behind_on_canopy_for_a_day_raises(box):
    _beat(box, health=_health("0.2.931"))
    assert src.reconcile(timezone.now()) == []
    _since(box, hours=25)
    (r,) = src.reconcile(timezone.now())
    assert r.title == "cloud-ec2-live has not updated Canopy for 1 day"
    assert r.details.startswith("It runs canopy 0.2.931; 0.2.1010 has shipped (79 releases behind).")
    assert r.fingerprint == "canopy:0.2.931"
    alerts.tick(timezone.now())
    a = Alert.objects.get(kind=src.KIND)
    assert a.severity == "action"
    assert [x.id for x in src.actions(a, box["jj"])] == ["open", "dismiss"]


def test_a_laptop_gets_a_week(box):
    Runner.objects.filter(pk=box["runner"].pk).update(kind=Runner.EMDASH, name="acedimagi-mbp-cdp")
    box["runner"].refresh_from_db()
    _beat(box, health=_health("0.2.931"))
    _since(box, days=3)
    assert src.reconcile(timezone.now()) == []
    _since(box, days=21)
    (r,) = src.reconcile(timezone.now())
    assert r.title == "acedimagi-mbp-cdp has not updated Canopy for 3 weeks"


def test_a_quiet_box_raises_nothing(box):
    _beat(box, health=_health("0.2.931"))
    _since(box, days=3)
    Runner.objects.filter(pk=box["runner"].pk).update(last_heartbeat_at=timezone.now() - timedelta(hours=3))
    assert src.reconcile(timezone.now()) == []


def test_a_sleeping_laptop_keeps_the_alert_it_has(box):
    """It sleeps many times a day: a nap neither closes the alert nor undoes a Dismiss."""
    def heard(**ago):
        Runner.objects.filter(pk=box["runner"].pk).update(last_heartbeat_at=timezone.now() - timedelta(**ago))
        alerts.tick(timezone.now())
        return Alert.objects.filter(kind=src.KIND).first()

    Runner.objects.filter(pk=box["runner"].pk).update(kind=Runner.EMDASH)
    box["runner"].refresh_from_db()
    _beat(box, health=_health("0.2.931"))
    _since(box, days=8)
    assert heard(hours=3) is None  # asleep: nothing new is raised
    assert heard(seconds=0).status == Alert.OPEN
    assert heard(hours=3).status == Alert.OPEN
    alerts.act(Alert.objects.get(kind=src.KIND), box["jj"], "dismiss")
    assert heard(hours=3).status == Alert.DISMISSED
    assert heard(seconds=0).status == Alert.DISMISSED
    assert heard(days=8).status == Alert.RESOLVED


def test_a_cloud_box_switched_off_closes_its_alert(box):
    _beat(box, health=_health("0.2.931"))
    _since(box, days=2)
    alerts.tick(timezone.now())
    assert Alert.objects.get(kind=src.KIND).status == Alert.OPEN
    Runner.objects.filter(pk=box["runner"].pk).update(last_heartbeat_at=timezone.now() - timedelta(hours=3))
    alerts.tick(timezone.now())
    assert Alert.objects.get(kind=src.KIND).status == Alert.RESOLVED


# --- a refresh says what is still on its way ----------------------------------

def test_a_refresh_whose_code_has_not_arrived_reads_updating(box):
    _beat(box, code_sha="a" * 40, code_committed_at=SHIPPED_AT - DAY, health=_health("0.2.931"))
    box["client"].post(f"/api/harness/runners/{box['runner'].id}/refresh")
    mail.outbox.clear()
    # The bootstrap brings the canopy CLI; the runner code comes later through its updater.
    out = _beat(box, code_sha="a" * 40, code_committed_at=SHIPPED_AT - DAY,
                health=_health("0.2.1010", booted=timezone.now().timestamp() + 5))
    assert out["refresh_pending"] is False  # the box's restart flag: it did restart
    st = out["refresh"]
    assert st["state"] == "updating"
    assert st["updating"] == [{"name": "runner code", "have": "aaaaaaaaa", "want": "bbbbbbbbb"}]
    title, body = runner_refresh.message(box["runner"])
    assert "Still updating: runner code aaaaaaaaa → bbbbbbbbb" in body
    # The code arrives: done.
    out = _beat(box, health=_health("0.2.1010", booted=timezone.now().timestamp() + 5))
    assert out["refresh"]["state"] == "done" and out["refresh"]["updating"] == []


def test_long_after_the_refresh_a_lagging_part_is_behind_not_updating(box):
    _beat(box, code_sha="a" * 40, code_committed_at=SHIPPED_AT - DAY, health=_health("0.2.931"))
    box["client"].post(f"/api/harness/runners/{box['runner'].id}/refresh")
    _beat(box, code_sha="a" * 40, code_committed_at=SHIPPED_AT - DAY,
          health=_health("0.2.1010", booted=timezone.now().timestamp() + 5))
    Runner.objects.filter(pk=box["runner"].pk).update(
        refresh_finished_at=timezone.now() - runner_refresh.UPDATING_FOR - timedelta(minutes=1))
    box["runner"].refresh_from_db()
    assert runner_refresh.status(box["runner"]).state == "done"
    assert runner_behind.signal(box["runner"]) is not None
