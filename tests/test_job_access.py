"""A plain job's own limited login (`harness/job_access.py`): who may give it, that it opens only what
was named, and only while that very job runs."""
from __future__ import annotations

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent, AgentAdmin
from apps.harness import job_access, schedule_turns
from apps.harness.models import AgentSchedule, Turn
from apps.mail.models import MailDomain, MailMessage, MailRoute, MailThread
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from tests.fixtures.accounts import logged_in as browser
from tests.fixtures.stored_agents import _runner_client
from tests.fixtures.turns import agent_login
from tests.token_helpers import pat_client

pytestmark = pytest.mark.django_db
J = "application/json"
URL = "/api/agents/desk/triggers/"
THREADS = "/api/job-access/mail/threads"


class W:
    pass


@pytest.fixture()
def w(settings):
    settings.MAIL_ENABLED = True
    w = W()
    w.ws = a_workspace("acme")
    w.owner = a_member(workspace=w.ws, email="owner@example.com", role=M.OWNER)
    w.editor = a_member(workspace=w.ws, email="ed@example.com", role=M.EDITOR)
    w.agent = Agent.objects.create(slug="desk", name="Desk", workspace=w.ws, owner=w.owner,
                                   repo_url="https://github.com/acme/desk")
    w.other = Agent.objects.create(slug="else", name="Else", workspace=w.ws, owner=w.owner)
    w.domain = MailDomain.objects.create(workspace=w.ws, name="example.com", status="verified")
    for local, agent in (("help", w.agent), ("desk", w.agent), ("else", w.other)):
        MailRoute.objects.create(domain=w.domain, local_part=local, kind="agent", agent=agent)
    make = AgentSchedule.objects.create
    w.target = make(agent=w.agent, name="Tickets", prompt="/desk:tickets", cron="0 9 * * *", enabled=False, created_by=w.owner)
    w.second = make(agent=w.agent, name="Report", prompt="/desk:report", cron="0 9 * * *", created_by=w.owner)
    w.theirs = make(agent=w.other, name="Theirs", prompt="/else:x", cron="0 9 * * *", created_by=w.owner)
    w.job = make(agent=w.agent, name="Check", prompt="", job="check", job_repo="acme/desk", cron="*/5 * * * *",
                 routing=Turn.CLOUD_ONLY, grace_minutes=125, created_by=w.owner,
                 job_access={"read_mail": ["help@example.com"], "run_now": [w.target.pk]})
    w.box_client, w.box = _runner_client(w.owner, w.ws, w.agent)
    return w


def thread(w, address="help@example.com", agent=None, **kw):
    t = MailThread.objects.create(workspace=w.ws, agent_slug=(agent or w.agent).slug, address=address,
                                  subject="Broken", last_message_at=timezone.now(), message_count=1, **kw)
    MailMessage.objects.create(thread=t, workspace=w.ws, direction="in", mailbox=address, subject="Broken",
                               message_id=f"<{t.pk}@example.org>", from_addr="a@example.org", text="It is broken")
    return t


def running(w, schedule=None):
    turn = schedule_turns.run_schedule_now(schedule or w.job)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=w.box, claimed_at=timezone.now())
    turn.refresh_from_db()
    return turn


def login(w, turn, client=None, box=None):
    return (client or w.box_client).post(f"/api/harness/runners/{(box or w.box).pk}/turns/{turn.pk}/job-login")


def as_job(w, turn):
    r = login(w, turn)
    assert r.status_code == 200, r.content
    return Client(HTTP_X_CANOPY_JOB=r.json()["token"])


def press(c, schedule):
    return c.post(f"/api/job-access/schedules/{schedule.pk}/run-now")


# ---- who may give it, and what -----------------------------------------------------------------

def test_an_admin_gives_it_and_an_editor_may_not(w):
    one = f"{URL}{w.job.pk}"
    ask = {"job_access": {"read_mail": ["Desk@example.com"], "run_now": [w.second.pk]}}
    assert browser(w.editor).patch(one, ask, content_type=J).status_code == 403
    got = browser(w.owner).patch(one, ask, content_type=J).json()
    assert got["job_access"] == {"read_mail": ["desk@example.com"], "run_now": [w.second.pk]}
    assert got["job_may"] == ["Read all mail sent to and from desk@example.com",
                              "Start “Report”, even when it is switched off"]
    assert browser(w.owner).get(f"{URL}choices").json()["schedules"] == [
        {"id": w.second.pk, "name": "Report"}, {"id": w.target.pk, "name": "Tickets"}]


def test_only_what_exists_can_be_given_and_only_to_a_job(w):
    c, one = browser(w.owner), f"{URL}{w.job.pk}"
    for bad in ({"read_mail": ["else@example.com"]}, {"read_mail": ["x@example.org"]}, {"run_now": [w.theirs.pk]},
                {"run_now": [w.job.pk]}, {"run_now": [999999]}):
        assert c.patch(one, {"job_access": bad}, content_type=J).status_code == 422, bad
    ask = {"job_access": {"run_now": [w.target.pk]}}
    assert c.patch(f"{URL}{w.second.pk}", ask, content_type=J).status_code == 422
    r = c.post(URL, {"name": "N", "prompt": "/x", "cron": "0 9 * * *", **ask}, content_type=J)
    assert r.status_code == 422
    with pytest.raises(job_access.Invalid):
        job_access.clean({"send_mail": ["help@example.com"]}, w.agent)


def test_another_job_under_the_same_schedule_does_not_inherit_it(w):
    got = browser(w.owner).patch(f"{URL}{w.job.pk}", {"job": "other"}, content_type=J).json()
    assert got["job_access"] == {"read_mail": [], "run_now": []} and got["job_may"] == []


def test_a_job_without_it_gets_nothing(w):
    AgentSchedule.objects.filter(pk=w.job.pk).update(job_access={})
    w.job.refresh_from_db()
    turn = running(w)
    assert "job_access" not in turn.origin_ref and login(w, turn).status_code == 404


# ---- only the machine running it ---------------------------------------------------------------

def test_only_the_machine_running_the_job_collects_it(w):
    turn = running(w)
    got = login(w, turn).json()
    assert got["url"].endswith("/api/job-access") and got["header"] == "X-Canopy-Job"
    assert got["may"] == {"read_mail": ["help@example.com"], "run_now": [w.target.pk]}
    other_client, other = _runner_client(w.owner, w.ws, w.agent)
    assert login(w, turn, other_client, other).status_code == 404
    assert login(w, turn, other_client).status_code in (403, 404)
    assert login(w, turn, pat_client(w.owner)).status_code == 403
    assert login(w, turn, browser(w.owner)).status_code == 403


# ---- what it opens, and nothing else -----------------------------------------------------------

def test_it_reads_the_named_address_only(w):
    mine, archived = thread(w), thread(w, archived=True)
    hidden = [thread(w, "desk@example.com"), thread(w, "else@example.com", w.other), thread(w, spam=True),
              thread(w, trashed_at=timezone.now()), thread(w, owner=w.owner)]
    c = as_job(w, running(w))
    listed = c.get(THREADS, {"address": "help@example.com"}).json()
    assert [(t["thread_id"], t["newest"]) for t in listed["items"]] == [(str(mine.uuid), "in")]
    assert [t["thread_id"] for t in c.get(THREADS, {"address": "help@example.com", "archived": True}).json()["items"]
            ] == [str(archived.uuid)]
    assert c.get(f"{THREADS}/{mine.uuid}").json()["messages"][0]["text"] == "It is broken"
    mine.refresh_from_db()
    assert mine.unread                                            # reading marks nothing
    for address in ("desk@example.com", "else@example.com", "", "%"):
        assert c.get(THREADS, {"address": address}).status_code == 404
    for t in hidden:
        assert c.get(f"{THREADS}/{t.uuid}").status_code == 404
    assert c.get(f"{THREADS}/not-a-uuid").status_code == 404


def test_an_address_given_to_another_agent_since_is_closed(w):
    c = as_job(w, running(w))
    MailRoute.objects.filter(local_part="help").update(agent=w.other)
    assert c.get(THREADS, {"address": "help@example.com"}).status_code == 404


def test_it_starts_the_named_schedule_even_switched_off_and_once_a_run(w):
    turn = running(w)
    c = as_job(w, turn)
    assert press(c, w.target).json() == {"started": True}
    started = Turn.objects.get(origin_ref__schedule_id=w.target.pk)
    assert started.prompt.startswith("/desk:tickets") and started.initiator_kind == "system"
    assert press(c, w.target).json() == {"started": False}
    Turn.objects.filter(pk=started.pk).update(status=Turn.DONE)
    assert press(c, w.target).json() == {"started": False}         # this run had its one
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    assert press(as_job(w, running(w)), w.target).json() == {"started": True}
    w.target.refresh_from_db()
    assert w.target.enabled is False


@pytest.mark.parametrize("status", [Turn.QUEUED, Turn.RUNNING, Turn.NEEDS_HUMAN])
def test_a_run_already_there_is_left_alone(w, status):
    open_turn = schedule_turns.run_schedule_now(w.target)
    Turn.objects.filter(pk=open_turn.pk).update(status=status)
    assert press(as_job(w, running(w)), w.target).json() == {"started": False}
    open_turn.refresh_from_db()
    assert open_turn.status == status


def test_every_other_schedule_and_route_is_refused(w):
    c = as_job(w, running(w))
    for schedule in (w.second, w.theirs, w.job):
        assert press(c, schedule).status_code == 404
    t = thread(w)
    for method, path in (
            ("get", "/api/agents/desk/"), ("get", "/api/mail/threads/acme?agent=desk"), ("get", URL),
            ("get", f"/api/mail/threads/acme/{t.uuid}"),
            ("post", f"/api/mail/threads/acme/{t.uuid}/reply"), ("post", "/api/mail/send"),
            ("post", f"{URL}{w.second.pk}/run-now"), ("post", "/api/harness/turns/"), ("get", "/api/me/"),
            ("get", "/api/tasks/"), ("get", f"/api/harness/runners/{w.box.pk}")):
        assert getattr(c, method)(path, *([{}, J] if method == "post" else [])).status_code in (401, 403, 404, 405), path
    assert not Turn.objects.filter(origin_ref__schedule_id=w.second.pk).exists()


def test_a_token_is_no_bearer_and_a_wrong_one_opens_nothing(w):
    raw = login(w, running(w)).json()["token"]
    for c in (Client(), Client(HTTP_AUTHORIZATION=f"Bearer {raw}"), Client(HTTP_X_CANOPY_JOB=raw + "x"),
              browser(w.owner), pat_client(w.owner)):
        assert c.get(THREADS, {"address": "help@example.com"}).status_code == 404
        assert press(c, w.target).status_code == 404


# ---- only while it runs, and only while it is still given --------------------------------------

@pytest.mark.parametrize("status", [Turn.DONE, Turn.FAILED, Turn.CANCELLED, Turn.LOST])
def test_it_ends_with_the_run(w, status):
    turn = running(w)
    c = as_job(w, turn)
    Turn.objects.filter(pk=turn.pk).update(status=status)
    assert c.get(THREADS, {"address": "help@example.com"}).status_code == 404
    assert press(c, w.target).status_code == 404 and login(w, turn).status_code == 404


def _taken(w):
    AgentSchedule.objects.filter(pk=w.job.pk).update(job_access={})


def _changed(w):
    AgentSchedule.objects.filter(pk=w.job.pk).update(job="another")


def _demoted(w):
    AgentSchedule.objects.filter(pk=w.job.pk).update(created_by=w.editor)


def _deleted(w):
    AgentSchedule.objects.filter(pk=w.job.pk).delete()


@pytest.mark.parametrize("change", [_taken, _changed, _demoted, _deleted])
def test_it_ends_when_it_is_taken_away(w, change):
    c = as_job(w, running(w))
    change(w)
    assert c.get(THREADS, {"address": "help@example.com"}).status_code == 404
    assert press(c, w.target).status_code == 404


def test_a_target_that_may_not_fire_says_so(w):
    c = as_job(w, running(w))
    w.gone = a_member(workspace=w.ws, email="gone@example.com", role=M.EDITOR)
    AgentSchedule.objects.filter(pk=w.target.pk).update(created_by=w.gone)
    w.gone.is_active = False
    w.gone.save()
    assert press(c, w.target).status_code == 409


def test_a_job_put_under_the_named_schedule_is_not_started(w):
    c = as_job(w, running(w))
    AgentSchedule.objects.filter(pk=w.target.pk).update(prompt="", job="x", job_repo="acme/desk",
                                                       routing=Turn.CLOUD_ONLY)
    assert press(c, w.target).status_code == 404


# ---- gaps the access review found --------------------------------------------------------------

@pytest.mark.parametrize("asker, code", [("editor", 403), ("owner", 200)])
def test_an_agent_that_is_an_admin_gives_it_only_for_a_person_who_may(w, asker, code):
    w.agent.user = a_member(workspace=w.ws, email="login@example.com", role=M.EDITOR)
    w.agent.save()
    AgentAdmin.objects.create(agent=w.agent, user=w.agent.user)
    r = agent_login(w.agent, w.box, by=getattr(w, asker)).patch(f"{URL}{w.job.pk}", {"job_access": {"run_now": [w.second.pk]}},
                                                content_type=J)
    assert r.status_code == code, r.content


def test_nobody_answering_for_the_job_ends_it(w):
    c = as_job(w, running(w))
    AgentSchedule.objects.filter(pk=w.job.pk).update(created_by=None)
    assert c.get(THREADS, {"address": "help@example.com"}).status_code == 404


def test_the_token_is_one_machines_run_of_the_turn(w):
    turn = running(w)
    c = as_job(w, turn)
    _, other = _runner_client(w.owner, w.ws, w.agent)
    Turn.objects.filter(pk=turn.pk).update(claimed_by=other, claimed_at=timezone.now())
    assert c.get(THREADS, {"address": "help@example.com"}).status_code == 404


def test_taken_away_between_asking_and_starting(w):
    turn = running(w)
    h = job_access.running(turn.pk)
    _taken(w)
    with pytest.raises(LookupError):
        job_access.run_now(h, w.target.pk)


def test_what_is_no_longer_there_does_not_block_a_change(w):
    gone, one = w.target.pk, f"{URL}{w.job.pk}"
    w.target.delete()
    ask = {"job_access": {"read_mail": ["help@example.com"], "run_now": [gone, w.second.pk]}}
    got = browser(w.owner).patch(one, ask, content_type=J)
    assert got.status_code == 200 and got.json()["job_access"]["run_now"] == [w.second.pk]
    assert browser(w.owner).patch(one, ask, content_type=J).status_code == 422      # no longer held: a mistake
