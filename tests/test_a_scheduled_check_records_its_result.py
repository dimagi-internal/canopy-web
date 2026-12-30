"""A schedule that names the finding it checks may record the result on it, and nothing else.

acme, as in `test_an_agent_sent_to_fix_a_record`: ada manages learning, otto does not. ada runs in a turn the clock
started for the owner, and sets up a check: the new schedule is ada's own, so no person answers for its turns."""
from __future__ import annotations

import datetime as dt

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents.models import Agent
from apps.brain.models import BrainOutput
from apps.canopy_sessions import carry_on
from apps.canopy_sessions.models import Session
from apps.events.models import Event
from apps.harness import schedule_services, schedule_turns, turn_asker
from apps.harness.models import AgentSchedule, ScheduleCheck, SentToFix, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in
from tests.fixtures.brain_world import member, user
from tests.test_an_agent_sent_to_fix_a_record import (  # noqa: F401 — `w` is the fixture
    J, PROOF, _agent, _asked, _dispatch, _get, _login, _running, _set, w)
from tests.test_brain_person_only import _oauth
from tests.token_helpers import bearer_client, pat_client

pytestmark = pytest.mark.django_db
WHY = "Closed the same card again and it came back."


def _clock(w, by="owner"):  # noqa: F811
    """ada, in a turn canopy's clock started for the owner."""
    return _login(w, _asked(w, "ada", w[by], initiator_kind="system", initiator_via="schedule:1",
                            initiator_assurance="internal"))


def _plan(client, finding, agent="ada", **kw):
    return client.post(f"/api/agents/{agent}/schedules/", {
        "name": "Check the fix", "prompt": "check it", "run_once_at": (timezone.now() + dt.timedelta(days=1)).isoformat(),
        **({"checks": {"kind": "finding", "id": finding.pk}} if finding else {}), **kw}, content_type=J)


def _planned(w, client=None, finding=None, **kw) -> AgentSchedule:  # noqa: F811
    r = _plan(client or _clock(w), finding or w["finding"], **kw)
    assert r.status_code == 201, r.content
    return AgentSchedule.objects.get(pk=r.json()["id"])


def _fires(w, schedule) -> Turn:  # noqa: F811
    turn, created = schedule_turns.fire_schedule(schedule, schedule.run_once_at)
    assert created
    return _running(turn, w)


def _edit(client, schedule, route="schedules", **changes):
    r = client.patch(f"/api/agents/{schedule.agent.slug}/{route}/{schedule.pk}", changes, content_type=J)
    assert r.status_code == 200, r.content
    return r.json()


def _nothing(w, client):  # noqa: F811
    """`client` neither opens nor sets the finding."""
    for r in (_get(client, w["finding"]), _set(client, w["finding"]), _set(client, w["finding"], status="open", why=WHY)):
        assert r.status_code in (401, 403, 404), (r.status_code, r.content[:300])
    w["finding"].refresh_from_db()
    assert w["finding"].status == "open" and not w["finding"].status_why


def _stands(w, status):  # noqa: F811
    BrainOutput.objects.filter(pk=w["finding"].pk).update(status=status)


# ---- what it gains --------------------------------------------------------------------------------------------

def test_without_checks_the_agents_own_schedule_can_record_nothing(w):  # noqa: F811
    schedule = AgentSchedule.objects.get(pk=_plan(_clock(w), None).json()["id"])
    _nothing(w, _login(w, _fires(w, schedule)))


def test_the_check_marks_it_done_with_proof_and_the_owner_answers(w):  # noqa: F811
    r = _plan(_clock(w), w["finding"])
    assert r.json()["checks"] == {"kind": "finding", "id": w["finding"].pk}
    assert "the one finding it checks" in r.json()["notice"]
    schedule = AgentSchedule.objects.get(pk=r.json()["id"])
    assert schedule.created_by == w["ada"].user                       # as before: it is the agent's own
    turn = _fires(w, schedule)
    assert turn_asker.accountable_person(turn) is None
    ada = _login(w, turn)
    assert _get(ada, w["finding"]).json()["sent_to_fix"] is True
    for short in ({"status": "done"}, {**PROOF, "refs": []}, {**PROOF, "checked": "merged"}):
        assert _set(ada, w["finding"], **short).status_code == 422, short
    assert _set(ada, w["finding"]).status_code == 200
    said = Event.objects.filter(source="brain.output", kind="output.status").latest("pk").payload
    assert said["agent"] == "ada" and said["for"] == w["owner"].email and said["sent_to_check"] is True


@pytest.mark.parametrize("was", ["open", "accepted", "done"])
def test_a_fix_that_did_not_hold_is_set_open_with_why(w, was):  # noqa: F811
    _stands(w, was)
    ada = _login(w, _fires(w, _planned(w)))
    for short in ({"status": "open"}, {"status": "open", "why": "  "}):
        r = _set(ada, w["finding"], **short)
        assert r.status_code == 422 and "`why`" in r.json()["detail"], r.content
    assert _set(ada, w["finding"], status="open", why=WHY).status_code == 200
    w["finding"].refresh_from_db()
    assert (w["finding"].status, w["finding"].status_why) == ("open", WHY)


def test_one_already_done_is_confirmed_only_with_proof(w):  # noqa: F811
    _stands(w, "done")
    ada = _login(w, _fires(w, _planned(w)))
    assert _set(ada, w["finding"], status="done", refs=PROOF["refs"]).status_code == 422
    assert _set(ada, w["finding"]).status_code == 200
    w["finding"].refresh_from_db()
    assert w["finding"].status == "done" and w["finding"].fix_proof


def test_a_manager_may_have_an_agent_that_manages_nothing_check(w):  # noqa: F811
    otto = _login(w, _fires(w, _planned(w, agent="otto")))
    assert _get(otto, w["finding"]).status_code == 200
    assert _set(otto, w["finding"], status="open", why=WHY).status_code == 200


def test_a_check_cut_off_and_carried_on_is_still_that_check(w):  # noqa: F811
    turn = _fires(w, _planned(w))
    session = Session.objects.create(workspace=w["ws"], agent=w["ada"], origin=Session.ORIGIN_WEB)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.FAILED)
    on = _running(carry_on.after_cut_off(session, turn, ref={}), w)
    assert _set(_login(w, on), w["finding"], status="open", why=WHY).status_code == 200


# ---- one result, and never over a person's ---------------------------------------------------------------------

def _refused(r, words):
    assert r.status_code == 403 and words in r.json()["detail"], r.content


def test_each_check_records_one_result(w):  # noqa: F811
    schedule = _planned(w, run_once_at=None, cron="0 9 * * *")
    now = timezone.now()
    ada = _login(w, _running(schedule_turns.fire_schedule(schedule, now)[0], w))
    assert _set(ada, w["finding"], status="open").status_code == 422            # a refused one is not a result
    assert _set(ada, w["finding"], status="open", why=WHY).status_code == 200
    for body in (PROOF, {"status": "open", "why": WHY}):
        _refused(_set(ada, w["finding"], **body), "records one")
    w["finding"].refresh_from_db()
    assert w["finding"].status == "open"
    Turn.objects.filter(agent=w["ada"]).update(status=Turn.DONE)
    later = _running(schedule_turns.fire_schedule(schedule, now + dt.timedelta(days=1))[0], w)
    assert _set(_login(w, later), w["finding"]).status_code == 200              # the next check has its own


def _cut_off(w, turn) -> Turn:  # noqa: F811
    session = Session.objects.create(workspace=w["ws"], agent=w["ada"], origin=Session.ORIGIN_WEB)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.FAILED)
    return _running(carry_on.after_cut_off(session, turn, ref={}), w)


def test_a_check_carried_on_has_no_second_result(w):  # noqa: F811
    turn = _fires(w, _planned(w))
    assert _set(_login(w, turn), w["finding"], status="open", why=WHY).status_code == 200
    _refused(_set(_login(w, _cut_off(w, turn)), w["finding"]), "records one")


def test_turns_that_went_on_before_any_result_share_the_one(w):  # noqa: F811
    first = _fires(w, _planned(w))
    second = _cut_off(w, first)
    third = _cut_off(w, second)
    assert _set(_login(w, third), w["finding"], status="open", why=WHY).status_code == 200
    for turn in (first, second):
        Turn.objects.filter(pk=third.pk).update(status=Turn.DONE)
        Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING)
        _refused(_set(_login(w, turn), w["finding"]), "records one")
        Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)


@pytest.mark.parametrize("status", ["open", "accepted", "done"])
def test_a_person_who_says_the_same_status_again_is_heard(w, status):  # noqa: F811
    _stands(w, status)
    turn = _fires(w, _planned(w))
    assert _set(logged_in(w["owner"]), w["finding"], status=status).status_code == 200
    for body in (PROOF, {"status": "open", "why": WHY}):
        _refused(_set(_login(w, turn), w["finding"], **body), "a person said")


def test_a_later_start_time_on_the_turn_changes_nothing(w):  # noqa: F811
    turn = _fires(w, _planned(w))
    assert _set(logged_in(w["owner"]), w["finding"], status="accepted").status_code == 200
    later = timezone.now() + dt.timedelta(hours=1)
    Turn.objects.filter(pk=turn.pk).update(started_at=later, claimed_at=later)       # its agent reports these
    _refused(_set(_login(w, turn), w["finding"]), "a person said")


@pytest.mark.parametrize("cut", [False, True])
@pytest.mark.parametrize("said", ["accepted", "done", "open"])
def test_what_a_person_set_since_the_check_started_stands(w, said, cut):  # noqa: F811
    _stands(w, "accepted" if said != "accepted" else "open")
    turn = _fires(w, _planned(w))
    assert _set(logged_in(w["owner"]), w["finding"], status=said).status_code == 200
    ada = _login(w, _cut_off(w, turn) if cut else turn)
    for body in (PROOF, {"status": "open", "why": WHY}):
        _refused(_set(ada, w["finding"], **body), "a person said")
    w["finding"].refresh_from_db()
    assert (w["finding"].status, w["finding"].status_by) == (said, w["owner"])


def test_what_a_person_set_before_or_an_agent_set_since_does_not_stop_it(w):  # noqa: F811
    assert _set(logged_in(w["owner"]), w["finding"], status="accepted").status_code == 200
    turn = _fires(w, _planned(w))
    assert _set(_login(w, _asked(w, "ada", w["owner"])), w["finding"]).status_code == 200
    assert _set(_login(w, turn), w["finding"], status="open", why=WHY).status_code == 200


# ---- what stays refused ---------------------------------------------------------------------------------------

def test_no_other_status_finding_list_or_change(w):  # noqa: F811
    ada = _login(w, _fires(w, _planned(w)))
    for status in ("accepted", "dismissed"):
        r = _set(ada, w["finding"], status=status, why=WHY)
        assert r.status_code == 403 and "sent to check" in r.json()["detail"], r.content
    assert _get(ada, w["other"]).status_code == 403 and _set(ada, w["other"]).status_code == 403
    assert ada.get("/api/brain/outputs/").status_code == 403
    for tail, body in (("refs", {"refs": PROOF["refs"]}), ("merge", {"duplicate": w["other"].pk}), ("fix", {}),
                       ("uncount", {"session_id": str(w["session"].pk), "why": "no"})):
        r = ada.post(f"/api/brain/outputs/{w['finding'].pk}/{tail}", body, content_type=J)
        assert r.status_code in (403, 404), (tail, r.status_code)
    assert _dispatch(ada, "finding", w["finding"]).status_code == 403           # nor sends another
    assert _plan(ada, w["finding"], name="Again").status_code == 403            # nor plans the next check
    _stands(w, "dismissed")                                                     # the people's decision stands
    assert _set(ada, w["finding"], status="open", why=WHY).status_code == 403


def test_only_someone_who_may_set_its_status_plans_a_check(w):  # noqa: F811
    WorkspaceMembership.objects.filter(user=w["alice"]).update(role=WorkspaceMembership.EDITOR)
    senders = {"otto": (_login(w, _asked(w, "otto", w["owner"])), "otto"), "a member": (logged_in(w["alice"]), "ada"),
               "stored": (pat_client(w["ada"].user), "ada"), "ada for a member": (_clock(w, by="alice"), "ada"),
               "ada for nobody": (_login(w, _asked(w, "ada", None, initiator_kind="agent",
                                                   initiator_assurance="internal")), "ada")}
    for name, (client, agent) in senders.items():
        r = _plan(client, w["finding"], agent=agent)
        assert r.status_code in (403, 404) and r.json()["title"], (name, r.status_code, r.content[:200])
        assert _plan(client, None, agent=agent, name=f"plain {name}").status_code == 201, name     # only `checks` is refused
    assert not ScheduleCheck.objects.exists() and AgentSchedule.objects.count() == len(senders)


def test_a_check_never_crosses_organisations(w):  # noqa: F811
    away = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=w["owner"])
    member(w["owner"], away, WorkspaceMembership.OWNER)
    login = user("stranger-login")
    member(login, away)
    member(login, w["ws"])                                                      # a member here all the same
    Agent.objects.create(slug="stranger", name="Stranger", workspace=away, owner=w["owner"], user=login)
    r = _plan(logged_in(w["owner"]), w["finding"], agent="stranger")
    assert r.status_code == 422 and "leave out `checks`" in r.json()["detail"], r.content
    assert not AgentSchedule.objects.exists()


def test_a_job_and_a_caller_with_no_request_name_no_finding(w):  # noqa: F811
    r = _plan(logged_in(w["owner"]), w["finding"], prompt="", job="sweep", job_repo="acme/site", run_once_at=None,
              cron="0 9 * * *")
    assert r.status_code == 422 and "runs no agent" in r.json()["detail"], r.content
    with pytest.raises(schedule_services.InvalidSchedule):
        schedule_services.create_schedule(w["owner"], "ada", {
            "name": "x", "prompt": "x", "cron": "0 9 * * *", "checks": {"kind": "finding", "id": w["finding"].pk}})


def test_it_ends_with_the_turn_and_with_the_senders_right(w):  # noqa: F811
    schedule = _planned(w, agent="otto")
    turn = _fires(w, schedule)
    otto = _login(w, turn)
    assert _get(otto, w["finding"]).status_code == 200
    WorkspaceMembership.objects.filter(user=w["owner"]).update(role=WorkspaceMembership.VIEWER)
    _nothing(w, otto)
    WorkspaceMembership.objects.filter(user=w["owner"]).update(role=WorkspaceMembership.OWNER)
    assert _get(otto, w["finding"]).status_code == 200
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    _nothing(w, otto)
    _nothing(w, _login(w, _asked(w, "otto", w["owner"])))                       # another turn of the same agent


@pytest.mark.parametrize("what", ["confined", "sensitive", "contact", "learning run"])
def test_never_in_a_confined_sensitive_contact_or_learning_turn(w, what):  # noqa: F811
    turn = _fires(w, _planned(w))
    ada = _login(w, turn)
    assert _get(ada, w["finding"]).status_code == 200
    changed = {"confined": {"capability": "read"}, "contact": {"initiator_kind": "contact", "initiator_user": None},
               "learning run": {"initiator_via": "brain-run"}}.get(what)
    if changed is None:
        private = Session.objects.create(workspace=w["ws"], agent=w["ada"],
                                         metadata={"runner_requirements": ["sensitive_data"]})
        changed = {"agent": None, "chat_session": private}
    Turn.objects.filter(pk=turn.pk).update(**changed)
    _nothing(w, ada)


def test_run_now_carries_nothing(w):  # noqa: F811
    turn = schedule_turns.run_schedule_now(_planned(w), clicked_by=w["owner"])
    assert not SentToFix.objects.filter(turn=turn).exists()
    _nothing(w, _login(w, _running(turn, w)))


# ---- an edit --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("route", ["schedules", "triggers"])
@pytest.mark.parametrize("change", [{"prompt": "do something else"}, {"name": "Another"}, {"cron": "0 9 * * *"}])
def test_an_edit_by_someone_who_could_not_send_it_drops_the_link(w, route, change):  # noqa: F811
    w = {**w, "eve": _agent(w, "eve", WorkspaceMembership.EDITOR)}
    schedule = _planned(w)
    said = _edit(_login(w, _asked(w, "eve", w["owner"])), schedule, route, **change)
    assert said["checks"] is None and "no longer records its result" in said["notice"], said
    assert "a login that could not have made it" in said["notice"]
    assert not ScheduleCheck.objects.exists()
    schedule.refresh_from_db()
    if schedule.run_once_at:
        _nothing(w, _login(w, _fires(w, schedule)))


def test_the_checks_own_turn_cannot_give_itself_new_instructions(w):  # noqa: F811
    """No person answers for it, so it could not send an agent to the finding."""
    schedule = _planned(w)
    assert _edit(_login(w, _fires(w, schedule)), schedule, prompt="something else")["checks"] is None


def test_pausing_it_or_saying_the_same_again_keeps_the_link(w):  # noqa: F811
    schedule = _planned(w)
    w = {**w, "eve": _agent(w, "eve", WorkspaceMembership.EDITOR)}
    client = _login(w, _asked(w, "eve", w["owner"]))
    for change in ({"enabled": False}, {"enabled": True}, {"prompt": schedule.prompt}, {"notify": []}):
        said = _edit(client, schedule, **change)
        assert said["checks"] == {"kind": "finding", "id": w["finding"].pk} and said["notice"] == "", change
    assert ScheduleCheck.objects.get().sent_by == w["ada"].user


def test_an_edit_by_someone_who_may_send_it_makes_them_its_sender(w):  # noqa: F811
    schedule = _planned(w)
    assert _edit(logged_in(w["owner"]), schedule, prompt="look twice")["checks"]["id"] == w["finding"].pk
    link = ScheduleCheck.objects.get()
    assert (link.sent_by, link.answers_for) == (w["owner"], w["owner"])
    schedule.refresh_from_db()
    assert _set(_login(w, _fires(w, schedule)), w["finding"]).status_code == 200


@pytest.mark.parametrize("route", ["schedules", "triggers"])
def test_the_notice_blames_the_login_not_what_the_person_may_do(w, route):  # noqa: F811
    """The owner may set the finding's status, but not with an app's token."""
    schedule = _planned(w)
    said = _edit(bearer_client(_oauth(w["owner"])), schedule, route, prompt="something else")
    assert said["checks"] is None and "a login that could not have made it" in said["notice"], said
    assert "you" not in said["notice"].lower().split()
    assert _set(logged_in(w["owner"]), w["finding"], status="accepted").status_code == 200


@pytest.mark.parametrize("checks", [True, False])
def test_checks_is_refused_where_it_would_do_nothing(w, checks):  # noqa: F811
    schedule = _planned(w)
    owner = logged_in(w["owner"])
    given = {"kind": "finding", "id": w["other"].pk} if checks else None
    answers = [owner.patch(f"/api/agents/ada/{route}/{schedule.pk}", {"name": "New", "checks": given}, content_type=J)
               for route in ("schedules", "triggers")]
    answers.append(owner.post("/api/agents/ada/triggers/", {
        "name": "A trigger", "prompt": "x", "cron": "0 9 * * *", "checks": given}, content_type=J))
    for r in answers:
        assert r.status_code == 422 and "only when a schedule is made" in r.content.decode(), r.content
    schedule.refresh_from_db()
    assert schedule.name == "Check the fix" and AgentSchedule.objects.count() == 1
    assert ScheduleCheck.objects.get().record_id == w["finding"].pk


def test_a_runners_sync_reads_the_finding_with_its_schedule(w):  # noqa: F811
    """Each schedule costs four queries, checking a finding or not: whether an app owns it (two), its last run, its maker."""
    box = logged_in(w["owner"])

    def cost(n: int) -> int:
        with CaptureQueriesContext(connection) as ran:
            items = box.get(f"/api/harness/schedules/?runner_id={w['box'].pk}").json()["items"]
        assert len(items) == n
        assert not [q for q in ran.captured_queries if 'FROM "harness_schedulecheck"' in q["sql"]]
        return len(ran)

    _planned(w)
    cost(1)
    one = cost(1)
    _plan(_clock(w), None, name="Plain")
    _planned(w, name="Another")
    assert cost(3) - one == 2 * 4
