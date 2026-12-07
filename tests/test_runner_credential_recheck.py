""""Check again": a runner tests its Claude credentials now, not at the recorded reset.

For after a person reset or raised a subscription's usage. A cloud box keeps what
each credential proved and asks a capped one again only once its reset passes, and
it re-pauses itself on its next check if a person unpauses it by hand, so the lever
is the list's stamp: a box that sees it move with the same values asks every
credential again (`cloud_runner._reprobe`). A laptop parks itself until the reset;
the lever there is lifting that pause, and only that one.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.harness import runners as harness_runners
from apps.harness import services
from apps.harness.models import Runner, RunnerCredential, RunnerCredentialSet, RunnerLogin
from apps.passkeys.testing import grant_step_up
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def ctx():
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    c = Client()
    c.force_login(user)
    grant_step_up(c)
    return {"user": user, "ws": ws, "client": c}


def _runner(ctx, name, kind=Runner.CLOUD, **kw) -> Runner:
    return Runner.objects.create(name=name, kind=kind, workspace=ctx["ws"], owner=ctx["user"],
                                 status=Runner.ONLINE, last_heartbeat_at=timezone.now(), **kw)


def _recheck(ctx, runner):
    return ctx["client"].post(f"/api/harness/runners/{runner.pk}/credentials/recheck")


def _stamp(runner):
    cred = RunnerCredential.objects.filter(runner=runner).first()
    return cred.updated_at if cred else None


def _in(minutes):
    return timezone.now() + dt.timedelta(minutes=minutes)


def test_a_cloud_runner_is_asked_to_test_every_credential_again(ctx):
    runner = _runner(ctx, "cloud-ec2-live")
    RunnerLogin.objects.create(runner=runner, kind=RunnerLogin.TOKEN, key="aaaa0001", position=0)
    RunnerCredential.objects.create(runner=runner)
    before = _stamp(runner)
    res = _recheck(ctx, runner)
    assert res.status_code == 200, res.content
    assert res.json() == {"rechecking": ["cloud-ec2-live"], "unpaused": False,
                          "within_seconds": harness_runners.CLOUD_RECHECK_WITHIN_SECONDS}
    assert _stamp(runner) > before


def test_a_cloud_runners_own_cap_pause_is_left_for_the_box_to_lift(ctx):
    # Unpausing it here would only be undone: its next check still finds every
    # credential recorded as capped. The box lifts its pause once one answers.
    runner = _runner(ctx, "cloud-ec2-live")
    services.pause(runner, note="[box] Claude usage cap — resumes 23:00Z", until=_in(60))
    _recheck(ctx, runner)
    runner.refresh_from_db()
    assert runner.paused is True


def _set(ctx) -> RunnerCredentialSet:
    return RunnerCredentialSet.objects.create(owner=ctx["user"], workspace=ctx["ws"], name="jj credentials")


def test_every_runner_on_a_credential_set_tests_again(ctx):
    cset = _set(ctx)
    a = _runner(ctx, "fleet-a", credential_set=cset)
    b = _runner(ctx, "fleet-b", credential_set=cset)
    RunnerLogin.objects.create(credential_set=cset, kind=RunnerLogin.TOKEN, key="aaaa0001", position=0)
    for r in (a, b):
        RunnerCredential.objects.create(runner=r)
    before = {r.pk: _stamp(r) for r in (a, b)}
    res = _recheck(ctx, a)
    assert res.status_code == 200, res.content
    assert res.json()["rechecking"] == ["fleet-a", "fleet-b"]
    assert all(_stamp(r) > before[r.pk] for r in (a, b))


def test_only_the_sets_owner_rechecks_a_shared_list(ctx):
    cset = _set(ctx)
    runner = _runner(ctx, "fleet-a", credential_set=cset)
    sam = User.objects.create_user("sam", "sam@dimagi.com", "pw")
    WorkspaceMembership.objects.create(workspace=ctx["ws"], user=sam, role=WorkspaceMembership.OWNER)
    harness_runners.grant_runner_admin(runner, sam)
    c = Client()
    c.force_login(sam)
    grant_step_up(c)
    assert _recheck({"client": c}, runner).status_code == 403


def test_a_laptops_usage_cap_pause_is_lifted(ctx):
    laptop = _runner(ctx, "jj-mbp-cdp", kind=Runner.EMDASH)
    services.pause(laptop, note="Claude usage cap — resumes 2026-12-07T23:00Z: You've hit your weekly limit",
                   until=_in(300))
    res = _recheck(ctx, laptop)
    assert res.status_code == 200, res.content
    assert res.json() == {"rechecking": ["jj-mbp-cdp"], "unpaused": True, "within_seconds": 0}
    laptop.refresh_from_db()
    assert (laptop.paused, laptop.unpause_at) == (False, None)
    assert laptop.live_status == Runner.ONLINE


@pytest.mark.parametrize("note,until", [
    ("moving work off this account", None),          # a person's open-ended pause
    ("back after lunch", 60),                         # a person's timed pause
    ("Claude usage cap — resumes 23:00Z", None),      # a cap note, but a person made it open-ended
])
def test_a_persons_pause_on_a_laptop_is_never_lifted(ctx, note, until):
    laptop = _runner(ctx, "jj-mbp-cdp", kind=Runner.EMDASH)
    services.pause(laptop, note=note, until=_in(until) if until else None)
    res = _recheck(ctx, laptop)
    assert res.json()["unpaused"] is False
    laptop.refresh_from_db()
    assert laptop.paused is True


def test_an_unpaused_laptop_is_left_alone(ctx):
    laptop = _runner(ctx, "jj-mbp-cdp", kind=Runner.EMDASH)
    assert _recheck(ctx, laptop).json() == {"rechecking": [], "unpaused": False, "within_seconds": 0}


def test_the_prefix_matches_what_the_laptop_runner_writes():
    hooks = (REPO / "runner/canopy_runner/canopy_runner/hooks.py").read_text()
    assert f'note = (f"{harness_runners.LAPTOP_CAP_PAUSE_PREFIX} — resumes' in hooks


def test_the_window_matches_the_cloud_boxes_reread():
    src = (REPO / "runner/ec2/cloud_runner.py").read_text()
    assert f"CREDENTIAL_REREAD_SECONDS = {harness_runners.CLOUD_RECHECK_WITHIN_SECONDS}\n" in src
    # The re-read that sees a re-stamped, unchanged list asks every credential again.
    assert "_reprobe([c[0] for c in fresh])" in src
