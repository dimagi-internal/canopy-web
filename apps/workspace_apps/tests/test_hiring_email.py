"""Every email the bundled Hiring app sends, as it ships: clean on ordinary records, and only to those it should reach."""
from __future__ import annotations

import datetime as dt

import pytest
from django.test import Client
from django.utils import timezone

from apps.workspace_apps import services
from apps.workspace_apps.app_email import screen
from apps.workspace_apps.models import AppEmail, AppRecord
from tests.fixtures.workspace_apps import J, _act, _client, _job

pytestmark = pytest.mark.django_db
E = "/api/workspace-apps/dimagi/hiring/email"


@pytest.fixture()
def rec(world, hiring, emailing):
    c = _client(world["editor"])
    c.job = _job(c)
    r = _act(c, "add_candidate", {"job": c.job, "name": "Zoë O'Brien-Nkrumah", "email": "zoe@applicants.dev"})
    c.cand = r.json()["id"]
    return c


def _mail(action):
    return {e.to: e for e in AppEmail.objects.filter(action=action)}


def _slot(days=6):
    return {"date": (timezone.now() + dt.timedelta(days=days)).date().isoformat(), "time": "14:30"}


def _iv(rec, **kw):
    return {"application": rec.cand, "job": rec.job, "kind": "Technical", "duration": 45, "timezone": "Africa/Nairobi",
            "interviewers": "kim@dimagi.com, lee@dimagi.com", **kw}


def test_no_message_is_held_on_the_apps_own_samples(world, hiring, emailing):
    got = _client(world["admin"]).get(E).json()["messages"]
    assert len(got) == len(screen.emails_of(hiring.manifest))
    odd = {m["name"]: m["sample"]["problems"] for m in got if m["sample"] and m["sample"]["problems"] and not m["own_words"]}
    assert odd == {}
    assert all(m["sample"] for m in got)


def test_scheduling_and_cancelling_an_interview(emailing, rec):
    r = _act(rec, "schedule_interview", _iv(rec, **_slot(), meeting_link="https://meet.dimagi.com/abc"))
    assert r.status_code == 200, r.content
    mail = _mail("schedule_interview")
    assert sorted(mail) == ["kim@dimagi.com", "lee@dimagi.com", "zoe@applicants.dev"]
    assert {(e.state, str(e.reasons)) for e in mail.values()} == {("queued", "[]")}
    mine, theirs = mail["zoe@applicants.dev"], mail["kim@dimagi.com"]
    assert "Zoë" not in mine.body and "Africa/Nairobi" in mine.body and "T113000Z" in mine.ics  # 14:30 in Nairobi
    assert "Zoë O'Brien-Nkrumah" in theirs.body and "Join: https://meet.dimagi.com/abc" in theirs.body
    emailing.go()
    r = rec.post("/api/workspace-apps/dimagi/hiring/actions/cancel_interview", {"record": r.json()["id"], "input": {}},
                 content_type=J)
    off = _mail("cancel_interview")
    assert sorted(off) == sorted(mail) and {e.state for e in off.values()} == {"queued"}, r.content
    assert all("METHOD:CANCEL" in e.ics for e in off.values())
    uid = [line for line in mine.ics.splitlines() if line.startswith("UID")]
    assert uid and uid[0] in off["zoe@applicants.dev"].ics


def test_an_interview_with_no_link_and_one_nobody_picked_a_time_for(emailing, rec):
    r = _act(rec, "schedule_interview", _iv(rec, **_slot()))
    body = _mail("schedule_interview")["zoe@applicants.dev"].body
    assert "Join" not in body and "{{" not in body
    slot = _slot(7)
    r = _act(rec, "request_availability", _iv(rec, slot_options=f"{slot['date']} {slot['time']}"))
    asked = _mail("request_availability")["zoe@applicants.dev"]
    assert (asked.state, asked.reasons) == ("queued", []) and "/l/" in asked.body
    rec.post("/api/workspace-apps/dimagi/hiring/actions/cancel_interview", {"record": r.json()["id"], "input": {}}, content_type=J)
    off = _mail("cancel_interview")["zoe@applicants.dev"]
    assert "planned" not in off.body and off.ics == ""


def test_the_candidates_own_choice_of_time_confirms_it_to_everyone(hiring, emailing, rec):
    slot = _slot(7)
    r = _act(rec, "request_availability", _iv(rec, slot_options=f"{slot['date']} {slot['time']}"))
    token = services.mint_link(hiring, "schedule", AppRecord.objects.get(pk=r.json()["id"]))
    r = Client().post(f"/api/public-apps/dimagi/hiring/link/{token}/actions/pick_slot", {"input": slot}, content_type=J)
    assert r.status_code == 200, r.content
    mail = _mail("pick_slot")
    assert len(mail) == 3 and {(e.state, str(e.reasons)) for e in mail.values()} == {("queued", "[]")}


def test_a_candidate_marked_do_not_email_gets_nothing_and_the_interviewers_do(emailing, rec):
    r = rec.post("/api/workspace-apps/dimagi/hiring/actions/update_candidate",
                 {"record": rec.cand, "input": {"do_not_email": True}}, content_type=J)
    assert r.status_code == 200
    _act(rec, "schedule_interview", _iv(rec, **_slot()))
    assert sorted(_mail("schedule_interview")) == ["kim@dimagi.com", "lee@dimagi.com"]


def test_asking_an_approver_again_is_no_repeat_and_says_what_for(emailing, rec):
    r = _act(rec, "add_approver", {"kind": "Job", "job": rec.job, "approver": "boss@dimagi.com", "summary": "Two engineers"})
    first = _mail("add_approver")["boss@dimagi.com"]
    assert first.state == "queued" and "Two engineers" in first.body
    AppEmail.objects.update(created_at=timezone.now() - dt.timedelta(hours=1), state="sent", claimed_at=timezone.now())
    AppRecord.objects.filter(pk=r.json()["id"]).update(data={**AppRecord.objects.get(pk=r.json()["id"]).data, "status": "declined"})
    rec.post("/api/workspace-apps/dimagi/hiring/actions/reset_approval", {"record": r.json()["id"], "input": {}}, content_type=J)
    assert _mail("reset_approval")["boss@dimagi.com"].state == "queued"


def test_the_setup_list_ticks_email_when_it_is_on(world, hiring):
    from apps.workspace_apps.app_email import control

    def done():
        return next(s["done"] for s in services.setup_status(hiring)["steps"] if s["id"] == "wording")
    assert done() is False
    control.set_app(hiring, on=True, user=world["admin"], reply_to="people@dimagi.com")
    assert done() is True
