"""A box's Claude credential alerts land, and reach a person.

A box that posts `claude_auth_required` to the flat `POST /api/events/` while its
owner is in two workspaces has no default workspace to file it in. Nothing but the
admin event log reads `runner.credential` rows, so nobody would be told.
So an alert posted with a runner token files in the runner's workspace. The two
NOTICES (usage cap, API-key fallback) mail and push the runner's approvers once a
day; the two ALERTS (`claude_auth_required`, `claude_credit_exhausted`) are the
unified `runner_credential` alert, raised from the report where no probe check
already raises it — never a mail of their own.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client
from django.utils import timezone

from apps.events.models import Event
from apps.harness import aws_iam_proof
from apps.harness.models import Runner, RunnerAccessToken, RunnerAdmin, RunnerDeviceKey
from apps.push import services as push_services
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db

ROLE = "arn:aws:iam::123456789012:role/canopy-cloud-runner-fork-RunnerRole"


@pytest.fixture
def box(monkeypatch):
    users = get_user_model().objects
    jj = users.create_user(username="jj", email="jj@dimagi.com")
    admin = users.create_user(username="ad", email="ad@dimagi.com")
    ws_a = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    ws_b = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj)
    for ws in (ws_a, ws_b):
        WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    runner = Runner.objects.create(name="cloud-ec2-fork", kind=Runner.CLOUD, owner=jj, workspace=ws_b,
                                   status=Runner.ONLINE, last_heartbeat_at=timezone.now(),
                                   capabilities={})
    RunnerAdmin.objects.create(runner=runner, user=admin)
    key = RunnerDeviceKey.objects.create(
        runner=runner, kind=RunnerDeviceKey.AWS_IAM, role_arn=ROLE,
        jkt=aws_iam_proof.role_jkt(ROLE), status=RunnerDeviceKey.ACTIVE)
    raw, _ = RunnerAccessToken.mint(key)
    pushed: list[tuple[str, str]] = []
    monkeypatch.setattr(push_services, "send_to_user",
                        lambda user, title, body, url: pushed.append((user.username, url)) or 1)
    return {"user": jj, "runner": runner, "ws_b": ws_b, "token": raw, "pushed": pushed}


def _alert(kind="claude_usage_exhausted", key="usage-exhausted:cloud-ec2-fork"):
    return {"items": [{
        "source": "runner.credential", "kind": kind, "level": "error", "key": key,
        "summary": "Every Claude credential on cloud-ec2-fork is at its usage cap.",
    }]}


def _post(box, body, bearer=None):
    return Client().post("/api/events/", body, content_type="application/json",
                         HTTP_AUTHORIZATION=f"Bearer {bearer or box['token']}")


def test_runner_token_records_in_the_runners_workspace(box):
    res = _post(box, _alert())
    assert res.status_code == 200, res.content
    assert Event.objects.get().workspace_id == box["ws_b"].pk


def test_the_runners_workspace_is_used_only_where_the_owner_may_record(box):
    """The box was paired in `connect`; its owner is a viewer there now. The
    runner's workspace is then no answer, and the owner's default (none: two
    memberships) applies, exactly as for any caller."""
    WorkspaceMembership.objects.filter(workspace=box["ws_b"], user=box["user"]).update(
        role=WorkspaceMembership.VIEWER)
    res = _post(box, _alert())
    assert res.status_code == 422
    assert Event.objects.count() == 0
    assert mail.outbox == []


def test_the_owners_pat_still_needs_a_workspace(box):
    from apps.tokens.models import PersonalToken

    raw, _ = PersonalToken.create_for_user(user=box["user"], label="t")
    res = _post(box, _alert(), bearer=raw)
    assert res.status_code == 422


def test_a_credential_event_mails_the_approvers(box):
    _post(box, _alert())
    assert len(mail.outbox) == 2
    assert sorted(m.to[0] for m in mail.outbox) == ["ad@dimagi.com", "jj@dimagi.com"]
    msg = mail.outbox[0]
    assert "cloud-ec2-fork" in msg.subject and "cloud-ec2-fork" in msg.body
    assert f"/w/{box['runner'].workspace_id}/runners/{box['runner'].pk}" in msg.body
    assert sorted(u for u, _ in box["pushed"]) == ["ad", "jj"]


def test_repeat_same_day_does_not_mail_again(box):
    _post(box, _alert())
    _post(box, _alert())
    assert len(mail.outbox) == 2
    assert Event.objects.get().count == 2


def test_the_next_day_mails_again(box):
    _post(box, _alert())
    Event.objects.update(last_seen_at=timezone.now() - dt.timedelta(days=1))
    _post(box, _alert())
    assert len(mail.outbox) == 4


def test_the_api_key_fallback_mails_too(box):
    _post(box, _alert(kind="claude_api_key_fallback", key="claude_api_key_fallback:cloud-ec2-fork"))
    assert len(mail.outbox) == 2


def _unified():
    from apps.attention.models import Alert

    return list(Alert.objects.filter(kind="runner_credential").order_by("pk"))


def test_auth_required_with_no_probe_check_is_the_unified_alert_not_a_mail(box):
    """No `claude.probe.*` check covers it (an older box, a laptop): the report is
    recorded on the runner and raised as `runner_credential` — one alert, no mail."""
    from apps.attention import alerts

    # A blocking notice goes to the closers in the alert's workspace tree.
    WorkspaceMembership.objects.create(workspace=box["ws_b"], user=RunnerAdmin.objects.get().user,
                                       role=WorkspaceMembership.EDITOR)
    _post(box, _alert(kind="claude_auth_required", key="auth-required:cloud-ec2-fork"))
    assert mail.outbox == [] and box["pushed"] == []
    (a,) = _unified()
    assert a.subject_key == f"runner:{box['runner'].pk}:cred:reported:claude_auth_required"
    assert a.title == "A Claude credential on cloud-ec2-fork needs signing in again"
    assert a.workspace_id == "connect" and a.severity == "blocking"
    alerts.tick(timezone.now())
    assert sorted(m.to[0] for m in mail.outbox) == ["ad@dimagi.com", "jj@dimagi.com"]
    mail.outbox.clear()
    # The next day's report is the same alert, and tells no one again.
    Event.objects.update(last_seen_at=timezone.now() - dt.timedelta(days=1))
    _post(box, _alert(kind="claude_auth_required", key="auth-required:cloud-ec2-fork"))
    alerts.tick(timezone.now())
    assert len(_unified()) == 1 and mail.outbox == []


def test_a_report_nobody_repeats_resolves_on_its_own(box):
    from apps.attention import alerts
    from apps.attention.models import Alert
    from apps.harness.alerts import runner_credential as src

    _post(box, _alert(kind="claude_auth_required", key="auth-required:cloud-ec2-fork"))
    alerts.tick(timezone.now())
    alerts.tick(timezone.now() + src.REPORT_RECENT + dt.timedelta(minutes=1))
    (a,) = _unified()
    assert a.status == Alert.RESOLVED and a.resolved_reason == Alert.REASON_SOURCE


def test_auth_required_when_the_probe_was_inconclusive_is_the_alert(box):
    box["runner"].health = {"checks": [{"name": "claude.probe.subscription-1", "status": "warn",
                                        "detail": "could not check: no answer within 60s"}]}
    box["runner"].save(update_fields=["health"])
    _post(box, _alert(kind="claude_auth_required", key="auth-required:cloud-ec2-fork"))
    assert mail.outbox == []
    assert len(_unified()) == 1


def test_a_signed_out_laptop_is_its_local_alert_until_it_signs_in(box):
    """A laptop's own signed-out mark is the state: the same subject its probe would
    make (`…:cred:local`), resolved when Claude answers there again."""
    from canopy_transcript import SIGNED_OUT_NOTE

    from apps.attention import alerts
    from apps.attention.models import Alert
    from apps.harness.alerts import runner_credential as src

    Runner.objects.filter(pk=box["runner"].pk).update(kind=Runner.EMDASH)
    box["runner"].refresh_from_db()
    _post(box, _alert(kind="claude_auth_required", key=f"auth-required:{box['runner'].pk}"))
    (a,) = _unified()
    assert a.subject_key == f"runner:{box['runner'].pk}:cred:local"
    assert a.title == "Claude is not signed in on cloud-ec2-fork"
    later = timezone.now() + src.SIGNED_OUT_GRACE + dt.timedelta(minutes=1)
    Runner.objects.filter(pk=box["runner"].pk).update(ready=False, ready_note=f"{SIGNED_OUT_NOTE}: x")
    alerts.tick(later)
    a.refresh_from_db()
    assert a.status == Alert.OPEN  # still signed out, long after the report
    Runner.objects.filter(pk=box["runner"].pk).update(ready=True, ready_note="")
    alerts.tick(later + dt.timedelta(minutes=1))
    a.refresh_from_db()
    assert a.status == Alert.RESOLVED


def test_auth_required_is_not_mailed_where_the_alert_covers_it(box):
    """A signed-out probe check is the `runner_credential` alert; its own
    blocking notice replaces this mail (tests/test_alerts_runner_credential.py)."""
    box["runner"].health = {"checks": [{"name": "claude.probe.subscription-1", "status": "fail",
                                        "detail": "not signed in — someone has to sign it in again"}]}
    box["runner"].save(update_fields=["health"])
    res = _post(box, _alert(kind="claude_auth_required", key="auth-required:cloud-ec2-fork"))
    assert res.status_code == 200
    assert Event.objects.get().kind == "claude_auth_required"
    assert mail.outbox == []
    assert box["pushed"] == []


def test_out_of_credit_is_the_unified_alert_not_a_mail(box):
    _post(box, _alert(kind="claude_credit_exhausted", key="credit-exhausted:cloud-ec2-fork"))
    assert mail.outbox == []
    (a,) = _unified()
    assert a.subject_key.endswith(":cred:reported:claude_credit_exhausted")
    assert "out of credit" in a.title


def test_out_of_credit_is_not_mailed_where_the_alert_covers_it(box):
    box["runner"].health = {"checks": [{"name": "claude.probe.api-key:aa", "status": "fail",
                                        "detail": "out of credit — someone has to add credit"}]}
    box["runner"].save(update_fields=["health"])
    _post(box, _alert(kind="claude_credit_exhausted", key="credit-exhausted:cloud-ec2-fork"))
    assert mail.outbox == []


def test_other_kinds_do_not_mail(box):
    _post(box, {"items": [{"source": "inbound.gmail", "kind": "gmail.push.missed",
                           "level": "error", "key": "eva@dimagi-ai.com", "summary": "x"}]})
    assert Event.objects.count() == 1
    assert mail.outbox == []
    assert box["pushed"] == []


def test_a_failed_notice_never_fails_the_recording(box, monkeypatch):
    from apps.harness import device_key_notify

    def boom(runner):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(device_key_notify, "approvers", boom)
    res = _post(box, _alert())
    assert res.status_code == 200
    assert Event.objects.count() == 1


_SIGNED_OUT = {"checks": [{"name": "claude.probe.subscription-1", "status": "fail",
                           "detail": "not signed in — someone has to sign it in again"}]}
_AUTH_REQUIRED = {"source": "runner.credential", "kind": "claude_auth_required", "level": "error",
                  "key": "auth-required:cloud-ec2-fork", "summary": "cloud-ec2-fork needs a Claude sign-in."}


def test_a_runner_with_no_workspace_raises_in_its_owners_workspace(box):
    """`Alert.workspace` is NOT NULL: a runner with no workspace has its alert in one its
    owner belongs to (`alerts.home`), where only those who may act on the runner see it."""
    from apps.harness import credential_notify

    runner = box["runner"]
    runner.health = _SIGNED_OUT
    runner.workspace = None
    runner.save()
    result = credential_notify.notify(runner, _AUTH_REQUIRED)
    assert result["raised"] and mail.outbox == []
    (a,) = _unified()
    assert a.workspace_id == "connect"  # jj's first membership, by slug


def test_a_retired_runner_raises_nothing(box):
    from apps.harness import credential_notify

    runner = box["runner"]
    runner.status = Runner.RETIRED
    runner.save()
    assert credential_notify.notify(runner, _AUTH_REQUIRED)["raised"] is False
    assert _unified() == [] and mail.outbox == []


def test_alert_covers_a_signed_out_runner_the_source_reconciles(box):
    from apps.harness import credential_notify
    from apps.harness.alerts import runner_credential as alerts_runner_credential

    box["runner"].health = _SIGNED_OUT
    box["runner"].save(update_fields=["health"])
    assert len(alerts_runner_credential.reconcile(timezone.now())) == 1
    assert credential_notify.alert_covers(box["runner"]) is True
    assert credential_notify.notify(box["runner"], _AUTH_REQUIRED)["raised"] is False
