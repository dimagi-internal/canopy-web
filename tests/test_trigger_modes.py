"""The Triggers tab says beforehand whether a trigger's next turn asks a person first
(`apps/harness/trigger_modes.py`). It must agree with what the claim then decides."""
from __future__ import annotations

import datetime as dt

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.admission.models import AdmissionRule
from apps.agents.models import Agent
from apps.harness import mailbox_trigger, schedule_hooks, schedule_services, trigger_modes, turn_asker, turn_mode
from apps.harness.models import AgentSchedule, MailboxArrival, Turn, TurnModeRule
from apps.harness.schedule_turns import run_schedule_now
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from tests.fixtures.accounts import logged_in as browser

pytestmark = pytest.mark.django_db
URL = "/api/agents/desk/triggers/"
EMAIL, CLOCK = Turn.ORIGIN_EMAIL, Turn.ORIGIN_CANOPY_SCHEDULER


@pytest.fixture()
def desk():
    ws = a_workspace("acme")
    owner = a_member(workspace=ws, email="owner@example.com", role=M.OWNER)
    a_member(workspace=ws, email="ed@example.com", role=M.EDITOR)
    return Agent.objects.create(slug="desk", name="Desk", workspace=ws, owner=owner, turn_mode="manual")


def a_trigger(desk, kind=AgentSchedule.MAILBOX, **kw):
    kw = {"name": kind, "prompt": "/x", "created_by": desk.owner, **kw}
    if kind == AgentSchedule.MAILBOX:
        kw["mailbox_address"] = "help@example.com"
    elif kind == AgentSchedule.INBOUND_MAIL:
        kw["sender_address"] = "alarm@example.org"
    else:
        kw["cron"] = "0 9 * * *"
    return AgentSchedule.objects.create(agent=desk, kind=kind, **kw)


def rule(desk, mode, source="", actor=""):
    TurnModeRule.objects.create(agent=desk, source=source, actor=actor, turn_mode=mode)


def said(desk, trigger):
    return trigger_modes.Modes(desk).of(trigger)["next_mode"]


def started(trigger):
    """The turn it really starts."""
    if trigger.kind == AgentSchedule.CRON:
        return run_schedule_now(trigger)
    MailboxArrival.objects.create(trigger=trigger, key="1", thread_id="t")
    MailboxArrival.objects.update(arrived_at=timezone.now() - dt.timedelta(days=1))
    assert mailbox_trigger.start_due() == 1
    return Turn.objects.latest("created_at")


@pytest.mark.parametrize("kind", [AgentSchedule.CRON, AgentSchedule.MAILBOX])
@pytest.mark.parametrize("own", ["", "manual"])
@pytest.mark.parametrize("switch, source, ruled", [
    ("manual", "", ""), ("auto", "", ""), ("manual", EMAIL, "auto"), ("auto", EMAIL, "manual"),
    ("manual", CLOCK, "auto"), ("auto", CLOCK, "manual")])
def test_it_says_what_the_claim_decides(desk, kind, own, switch, source, ruled):
    Agent.objects.filter(pk=desk.pk).update(turn_mode=switch)
    desk.refresh_from_db()
    if ruled:
        rule(desk, ruled, source=source)
    trigger = a_trigger(desk, kind, turn_mode=own)
    assert said(desk, trigger) == turn_mode.for_turn(started(trigger), fresh=True).mode


def test_mail_from_anybody_on_auto_says_so(desk):
    rule(desk, "auto", source=EMAIL)
    a_trigger(desk)
    a_trigger(desk, AgentSchedule.CRON)
    by_kind = {r["kind"]: r for r in browser(desk.owner).get(URL).json()["items"]}
    assert (by_kind["mailbox"]["next_mode"], by_kind["mailbox"]["own_rules_mode"]) == ("auto", "auto")
    assert by_kind["cron"]["next_mode"] == "manual"
    AgentSchedule.objects.filter(kind="mailbox").update(turn_mode="manual")
    by_kind = {r["kind"]: r for r in browser(desk.owner).get(URL).json()["items"]}
    assert (by_kind["mailbox"]["next_mode"], by_kind["mailbox"]["own_rules_mode"]) == ("manual", "auto")


def test_auto_of_its_own_holds_only_while_its_creator_is_an_admin(desk):
    trigger = a_trigger(desk, AgentSchedule.CRON, turn_mode="auto")
    assert said(desk, trigger) == "auto"
    trigger.created_by = desk.workspace.memberships.get(user__email="ed@example.com").user
    assert said(desk, trigger) == "manual"


def test_the_form_answers_for_whoever_would_set_it_up(desk):
    Agent.objects.filter(pk=desk.pk).update(turn_mode="auto")
    editor = desk.workspace.memberships.get(user__email="ed@example.com").user
    assert browser(desk.owner).get(f"{URL}choices").json()["own_rules"] == {
        "cron": "auto", "inbound_mail": "auto", "mailbox": "auto"}
    assert browser(editor).get(f"{URL}choices").json()["own_rules"]["cron"] == "manual"


def test_a_rule_about_the_one_sender_counts(desk):
    rule(desk, "auto", actor="alarm@example.org")
    ask = browser(desk.owner)
    assert ask.get(f"{URL}choices").json()["own_rules"]["inbound_mail"] == "manual"
    got = ask.get(f"{URL}choices", {"sender": "Alarm@example.org"}).json()["own_rules"]
    assert (got["inbound_mail"], got["mailbox"]) == ("auto", "manual")
    assert said(desk, a_trigger(desk, AgentSchedule.INBOUND_MAIL)) == "auto"


def test_an_admission_rule_that_may_raise_it_counts_as_acting(desk):
    trigger = a_trigger(desk)
    AdmissionRule.objects.create(workspace=desk.workspace, action="auto", runner_kind="cloud", reason="cloud")
    assert said(desk, trigger) == "auto"                         # not known yet which machine
    trigger.turn_mode = "manual"
    assert said(desk, trigger) == "manual"                       # its own manual is never raised
    AdmissionRule.objects.update(origin="slack")
    trigger.turn_mode = ""
    assert said(desk, trigger) == "manual"


def test_a_job_has_no_mode(desk):
    job = a_trigger(desk, AgentSchedule.CRON, job="sync", job_repo="acme/x")
    assert trigger_modes.Modes(desk).of(job) == {"own_rules_mode": "", "next_mode": ""}


def test_a_schedule_another_app_fires_claims_no_mode(desk, monkeypatch):
    """A check-in runs as whoever confirms it: "asks first" worked out from the schedule could be wrong."""
    trigger = a_trigger(desk, AgentSchedule.CRON)
    assert said(desk, trigger) == "manual"
    monkeypatch.setattr(schedule_hooks, "owns", lambda schedule: schedule.pk == trigger.pk)
    assert trigger_modes.Modes(desk).of(trigger) == {"own_rules_mode": "", "next_mode": ""}


def test_the_form_answers_for_whoever_the_trigger_would_be_recorded_to(desk, monkeypatch):
    """An agent asked by somebody who may not set one up makes it as itself, not as them."""
    Agent.objects.filter(pk=desk.pk).update(turn_mode="auto")
    viewer = a_member(workspace=desk.workspace, email="vi@example.com", role=M.VIEWER)
    monkeypatch.setattr(turn_asker, "asked_by", lambda user: turn_asker.OnBehalf(user=viewer, agent=desk, turn=None))
    assert schedule_services.trigger_choices(desk.owner, "desk")["own_rules"]["cron"] == "auto"


def test_a_long_list_reads_the_rules_once(desk):
    ask = browser(desk.owner)

    def reads():
        with CaptureQueriesContext(connection, ) as seen:
            assert ask.get(URL).status_code == 200
        return sum("turnmoderule" in q["sql"] or "admissionrule" in q["sql"] for q in seen)

    a_trigger(desk, AgentSchedule.CRON, name="one")
    few = reads()
    for n in range(5):
        a_trigger(desk, AgentSchedule.CRON, name=str(n))
    assert reads() == few == 2
