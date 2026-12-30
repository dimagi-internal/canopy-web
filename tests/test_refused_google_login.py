"""An agent whose Google login was revoked cannot do its turns. Each ends FAILED with the reason
(tests/test_turn_abort.py); this pins who hears of it: one alert per login, however each command words the
refusal, and the person each turn was for, a schedule's included, by canopy's own mail."""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from django.core import mail
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.models import Alert
from apps.canopy_sessions.models import Session
from apps.harness import auto_debug, schedule_turns, services, turn_abort
from apps.harness.models import AgentSchedule, FailureInvestigation, Runner, Turn
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_member, a_user, a_workspace
from tests.fixtures.built_once import built_once
from tests.fixtures.repair_agent import looks_into_failures

pytestmark = pytest.mark.django_db

#: One revoked login, as four commands of one day reported it.
REFUSALS = [
    'exit=1 iris-memory list failed: iris-memory: Get "https://www.googleapis.com/drive/v3/files?alt=json&corpora=allDri',
    "Exit code 1 path= Error: Google refused iris@example.com's login (400 Token has been expired or revoked.) — "
    "sign it in again: `gog login iris@example.com --client canopy` 372 /tmp/iris-O7ylsA/t.json",
    "iris-memory list failed: iris-memory: OAuth token expired or revoked (invalid_grant); run 'gog auth add "
    "<email>' to re-authorize. exit=1 CANOPY= 0.2.1014",
    'iris-memory list failed: iris-memory: Get "https://www.googleapis.com/drive/v3/files?alt=json&fields=next',
]


ws = pytest.fixture(a_workspace)


@pytest.fixture
def ada(ws):
    login = a_user("ada@dimagi-ai.com")
    return looks_into_failures(Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=a_user(), user=login))


@pytest.fixture
def iris(ws, ada):
    return Agent.objects.create(slug="iris", name="Iris", workspace=ws, owner=a_user())


@built_once
def box():
    return Runner.objects.create(name="cloud-ec2-2", kind=Runner.EMDASH, owner=a_member())


@pytest.fixture
def person(ws):
    user = a_user("asker@dimagi.com")
    WorkspaceMembership.objects.get_or_create(user=user, workspace=ws, defaults={"role": WorkspaceMembership.EDITOR})
    return user


@pytest.fixture(autouse=True)
def _no_push(monkeypatch):
    monkeypatch.setattr(alerts, "send_to_user", lambda *a, **kw: 0)


def _refused(agent, box, said=REFUSALS[0], **fields):
    values = {"origin": Turn.ORIGIN_API, "status": Turn.RUNNING, "claimed_by": box, "claimed_at": timezone.now(),
              "idempotency_key": str(uuid.uuid4()), **fields}
    turn = Turn.objects.create(agent=None if "chat_session" in fields else agent, **values)
    return turn_abort.abort(turn, reason=f"Bash failed on the agent's credentials: {said}", tool="Bash")


def _scheduled(agent, box, person, schedule, **kw):
    return _refused(agent, box, origin=Turn.ORIGIN_CANOPY_SCHEDULER, initiator_kind="system", initiator_user=person,
                    origin_ref={"schedule_id": schedule.pk, "schedule_name": schedule.name}, **kw)


@pytest.fixture
def briefings(iris, person):
    return AgentSchedule.objects.create(agent=iris, name="Morning briefings", prompt="/iris:briefings",
                                        cron="35 5 * * 1-5", created_by=person)


def _to(user):
    return [m for m in mail.outbox if m.to == [user.email]]


def test_one_revoked_login_is_one_alert_however_each_command_words_it(iris, box):
    for said in REFUSALS:
        _refused(iris, box, said)
    inv = FailureInvestigation.objects.get()
    assert inv.occurrences == len(REFUSALS)
    alert = Alert.objects.get(kind="turn_failure", status=Alert.OPEN)
    assert "its Google login was refused" in alert.details


def test_each_agents_login_is_its_own_alert(ws, iris, box):
    other = Agent.objects.create(slug="otto", name="Otto", workspace=ws)
    _refused(iris, box)
    _refused(other, box)
    assert FailureInvestigation.objects.count() == 2


def test_another_services_refusal_is_not_the_google_login(iris, box):
    _refused(iris, box)
    _refused(iris, box, "Salesforce: INVALID_SESSION_ID, invalid_grant")
    assert FailureInvestigation.objects.count() == 2


def test_who_set_up_a_schedule_is_told_its_run_did_not_happen(
        iris, box, person, briefings, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        _scheduled(iris, box, person, briefings)
    (sent,) = _to(person)
    assert "Iris couldn't finish “Morning briefings”" in sent.subject
    assert "Google refused Iris's login" in sent.body
    assert "is not run again by itself" in sent.body
    assert "googleapis" not in sent.body      # the raw error stays on the investigation


def test_a_schedule_is_told_once_per_outage_and_again_at_the_next_one(
        iris, ada, box, person, briefings, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        _scheduled(iris, box, person, briefings)
        _scheduled(iris, box, person, briefings)
    assert len(_to(person)) == 1
    with django_capture_on_commit_callbacks(execute=True):
        auto_debug.resolve(FailureInvestigation.objects.get(), note="Reconnected.", by=ada.user)
        _scheduled(iris, box, person, briefings)
    assert len(_to(person)) == 2


NO_LABS = "Labs has no saved login for this agent, so today's post was not written."


def _gives_up(box, schedule, reason=NO_LABS):
    """The clock fires `schedule`; its agent finds it cannot do it and says so."""
    turn = schedule_turns.run_schedule_now(schedule)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=box, claimed_at=timezone.now())
    turn.refresh_from_db()
    return turn_abort.abort(turn, reason=reason)


@pytest.mark.parametrize("set_up_by_the_agent", [False, True])
def test_a_scheduled_run_that_could_not_be_done_fails_and_its_person_hears_once(
        iris, box, person, briefings, set_up_by_the_agent, django_capture_on_commit_callbacks):
    told = person
    if set_up_by_the_agent:
        iris.user = a_user("iris@dimagi-ai.com")
        iris.save()
        WorkspaceMembership.objects.create(user=iris.user, workspace=iris.workspace, role=WorkspaceMembership.EDITOR)
        WorkspaceMembership.objects.get_or_create(user=iris.owner, workspace=iris.workspace,
                                                  defaults={"role": WorkspaceMembership.OWNER})
        AgentSchedule.objects.filter(pk=briefings.pk).update(created_by=iris.user)
        briefings.refresh_from_db()
        told = iris.owner
    with django_capture_on_commit_callbacks(execute=True):
        first = _gives_up(box, briefings)
        _gives_up(box, briefings, reason="No Labs token is declared, exit 1 in fetch_rows().")
    assert first.status == Turn.FAILED
    inv = FailureInvestigation.objects.get()                    # one fault, however each day's run worded it
    assert inv.occurrences == 2
    (sent,) = _to(told)
    assert "Iris couldn't finish “Morning briefings”" in sent.subject and "Google" not in sent.body
    assert "Labs has no saved login" in sent.body and "is not run again by itself" in sent.body


def test_every_scheduled_run_is_told_to_say_when_it_cannot_be_done(iris, briefings):
    turn = schedule_turns.run_schedule_now(briefings)
    assert turn.prompt.split("\n")[0] == briefings.prompt and "canopy turn abort" in turn.prompt
    slot, _ = schedule_turns.fire_schedule(briefings, timezone.now())
    assert "canopy turn abort" in slot.prompt


def test_the_agents_own_words_stay_on_the_investigation_when_a_person_could_not_read_them(
        iris, box, person, briefings, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        _gives_up(box, briefings, reason="ReadTimeoutError in fetch_rows() on the runner")
    (sent,) = _to(person)
    assert "ReadTimeoutError" not in sent.body and "had to stop before it was done" in sent.body


def test_a_scheduled_run_that_failed_some_other_way_tells_nobody_yet(
        iris, box, person, briefings, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        turn = Turn.objects.create(agent=iris, origin=Turn.ORIGIN_CANOPY_SCHEDULER, status=Turn.RUNNING,
                                   claimed_by=box, claimed_at=timezone.now(), idempotency_key="x", session_key="s-1",
                                   initiator_kind="system", initiator_user=person,
                                   origin_ref={"schedule_id": briefings.pk, "schedule_name": briefings.name})
        services.finish_turn(turn, status=Turn.FAILED, result_note="boom")
    assert FailureInvestigation.objects.count() == 1 and _to(person) == []


def test_who_wrote_in_is_told_their_message_was_not_answered(
        ws, iris, box, person, django_capture_on_commit_callbacks):
    thread = Session.objects.create(agent=iris, workspace=ws, origin=Session.ORIGIN_RUNNER, title="Quarterly plan")
    with django_capture_on_commit_callbacks(execute=True):
        _refused(iris, box, origin=Turn.ORIGIN_EMAIL, chat_session=thread, initiator_kind="user",
                 initiator_user=person, origin_ref={"subject": "Quarterly plan"})
    (sent,) = _to(person)
    assert "Iris couldn't finish your message “Quarterly plan”" in sent.subject


def test_a_login_refused_again_is_never_filed_as_the_old_fix_not_deployed(iris, ada, box):
    """A runner behind the last fix keeps its failure quiet; a login refused again is news on any code."""
    fixed_at = timezone.now()
    Runner.objects.filter(pk=box.pk).update(code_sha="1111111aaaa",
                                            code_committed_at=int((fixed_at - dt.timedelta(days=2)).timestamp()))
    box.refresh_from_db()
    _refused(iris, box)
    auto_debug.resolve(FailureInvestigation.objects.get(), note="It needed: reconnect the login.", by=ada.user,
                       fix_commit="abcdef1234567", fix_committed_at=fixed_at)
    _refused(iris, box)
    inv = FailureInvestigation.objects.get()
    assert inv.status == FailureInvestigation.ESCALATED and inv.handler_id == ada.owner_id
    assert "Google is refusing Iris's login again" in inv.ask
