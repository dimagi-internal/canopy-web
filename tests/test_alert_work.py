"""An alert an agent can handle goes to the agent, which is made to look at it, may hand it
to a person, and cannot sit on it (`apps/harness/alert_work.py`, `alerts.overdue`)."""
from __future__ import annotations

import datetime as dt
import sys
import types

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness import alert_work
from apps.harness.models import Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.repair_agent import looks_into_failures

pytestmark = pytest.mark.django_db

KIND = "fake_kind"
FIX = alerts.Action(id="fix", label="Fix", closes=True)
H = dt.timedelta(hours=1)


@pytest.fixture()
def w(monkeypatch, settings):
    org_owner = User.objects.create_user("owner", "owner@dimagi.com", "pw")
    bob = User.objects.create_user("bob", "bob@dimagi.com", "pw")
    login = User.objects.create_user("steward", "steward@dimagi-ai.com", "pw")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=org_owner)
    for user, role in ((org_owner, "owner"), (bob, "editor"), (login, "editor")):
        WorkspaceMembership.objects.get_or_create(workspace=ws, user=user, defaults={"role": role})
    agent = looks_into_failures(Agent.objects.create(slug="steward", name="Steward", email="steward@dimagi-ai.com", workspace=ws,
                                 owner=org_owner, user=login))
    mod = types.ModuleType("tests._fake_work_source")
    mod.KIND, mod.SEVERITY, mod.CONFIRM_WITHIN, mod.HANDLER = KIND, Alert.ACTION, None, alerts.AGENT
    mod.CLOSING_ACTION_IDS = ("fix",)
    mod.offered = {org_owner.pk: [FIX], bob.pk: [FIX]}
    mod.reconcile = lambda now: []
    mod.actions = lambda alert, user: list(mod.offered.get(user.pk, []))
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    monkeypatch.setattr(alerts, "SOURCES", [mod.__name__])
    return types.SimpleNamespace(owner=org_owner, bob=bob, login=login, ws=ws, agent=agent, source=mod)


def _raise(n=1, **kw):
    return alerts.Raise(subject_key=f"thing:{n}", workspace="acme", title=f"Thing {n} broke", url="/x",
                        scopes=("workspace:acme",), **kw)


def _tick(raises, at):
    alerts.apply_reconcile(KIND, raises, at)
    return Alert.objects.get(subject_key=raises[0].subject_key)


def test_a_new_alert_goes_to_the_steward_and_an_old_one_nobody_has_does_too(w):
    t0 = timezone.now()
    a = _tick([_raise()], t0)
    assert (a.handler_agent, a.handler_since, a.work_started_at) == (w.agent, t0, None)
    Alert.objects.update(handler_agent=None, handler_since=None)  # raised before kinds had handlers
    assert _tick([_raise()], t0 + H).handler_agent == w.agent


def test_with_no_steward_there_the_people_who_can_close_it_have_it(w):
    WorkspaceMembership.objects.filter(user=w.login).delete()
    a = _tick([_raise()], timezone.now())
    assert a.handler_agent is None and alerts.needs_you(a, w.owner, [FIX]) == alerts.LATER


def test_one_batched_turn_starts_for_everything_waiting_and_no_second_one(w):
    t0 = timezone.now()
    _tick([_raise(1), _raise(2)], t0)
    assert alert_work.start_waiting(t0 + H) == []  # it may still clear by itself
    [turn] = alert_work.start_waiting(t0 + 3 * H)
    assert turn.agent == w.agent and "Thing 1 broke" in turn.prompt and "Thing 2 broke" in turn.prompt
    assert "file_approval" in turn.prompt   # a yes is a button, never a message to pass on
    assert set(Alert.objects.values_list("work_started_at", flat=True)) == {turn.created_at}
    _tick([_raise(3)], t0)
    assert alert_work.start_waiting(t0 + 6 * H) == []  # one per EVERY
    assert Turn.objects.count() == 1


def test_a_turn_that_never_ran_started_nothing(w):
    t0 = timezone.now()
    _tick([_raise()], t0)
    [turn] = alert_work.start_waiting(t0 + 3 * H)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.FAILED)
    alert_work.start_waiting(t0 + 4 * H)
    assert Alert.objects.get().work_started_at is None


def test_an_agent_that_sits_on_it_loses_it_to_its_owner(w):
    t0 = timezone.now()
    a = _tick([_raise()], t0 - 2 * H)
    assert not alerts.overdue(a) and alerts.needs_you(a, w.owner, [FIX]) == alerts.NO
    Alert.objects.update(handler_since=t0 - 25 * H)
    a.refresh_from_db()
    assert alerts.overdue(a)
    assert alerts.needs_you(a, w.owner, [FIX]) == alerts.NOW
    assert alerts.needs_you(a, w.bob, [FIX]) == alerts.LATER
    Alert.objects.update(work_started_at=t0 - 2 * H)  # started, still in time
    a.refresh_from_db()
    assert not alerts.overdue(a)
    Alert.objects.update(work_started_at=t0 - dt.timedelta(days=4))
    a.refresh_from_db()
    assert alerts.overdue(a)


def test_what_the_source_says_of_the_work_is_kept(w):
    t0 = timezone.now()
    a = _tick([_raise(handler_agent=w.agent.pk, work=alerts.STARTED)], t0)
    assert a.work_started_at == t0
    a = _tick([_raise(handler_agent=w.agent.pk, work=alerts.STARTED)], t0 + H)
    assert a.work_started_at == t0
    a = _tick([_raise(handler_agent=w.agent.pk, work=alerts.NOTHING_OWED)], t0 + 2 * H)
    assert a.work_started_at == t0 + 2 * H
    a = _tick([_raise(handler_agent=w.agent.pk, work=alerts.TO_START, fingerprint="again")], t0 + 3 * H)
    assert a.work_started_at is None


def test_the_steward_hands_it_to_a_person_who_keeps_it_across_ticks(w):
    t0 = timezone.now()
    a = _tick([_raise()], t0)
    url = f"/api/me/alerts/{a.pk}/hand-off"
    body = {"what_to_do": "Restart that computer", "to_email": "bob@dimagi.com"}
    # Only the agent that has it, and it sees it with no action offered.
    assert _client(w.owner).post(url, body, content_type="application/json").status_code == 404
    c = _client(w.login)
    assert [r["id"] for r in c.get("/api/me/alerts/").json()] == [a.pk]
    # A person is never the messenger between canopy and an agent: a yes is an approval request.
    relay = c.post(url, {**body, "what_to_do": "Tell your agent to go ahead"}, content_type="application/json")
    assert relay.status_code == 422 and "file_approval" in relay.json()["detail"]
    r = c.post(url, body, content_type="application/json")
    assert r.status_code == 200, r.content
    a = _tick([_raise()], t0 + H)
    assert (a.handler_user, a.handler_agent) == (w.bob, None)
    assert alerts.needs_you(a, w.bob, [FIX]) == alerts.NOW
    # They left: it does not stay with someone who can no longer act.
    WorkspaceMembership.objects.filter(user=w.bob).delete()
    a = _tick([_raise()], t0 + 2 * H)
    assert (a.handler_user, a.handler_agent) == (None, w.agent)


def test_a_hand_off_goes_to_the_likely_person_and_only_to_one_who_can_close_it(w):
    a = _tick([_raise()], timezone.now())
    url, c = f"/api/me/alerts/{a.pk}/hand-off", _client(w.login)
    w.source.offered.pop(w.bob.pk)
    r = c.post(url, {"what_to_do": "x", "to_email": "bob@dimagi.com"}, content_type="application/json")
    assert r.status_code == 422 and "cannot close" in r.json()["detail"]
    w.source.default_person = lambda alert: w.bob  # cannot close it either, so its owner
    assert c.post(url, {"what_to_do": "Restart it"}, content_type="application/json").status_code == 200
    assert Alert.objects.get().handler_user == w.owner
