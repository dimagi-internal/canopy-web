"""One path out for app email: written with the action, sent once, by one sender, when every switch says yes.
Design: docs/architecture/app-email.md."""
from __future__ import annotations

import datetime as dt
import json
import threading

import pytest
from django.db import close_old_connections, connection
from django.utils import timezone

from apps.workspace_apps import services
from apps.workspace_apps.app_email import control, outbox, screen, sender
from apps.workspace_apps.models import (
    AppEmail,
    AppEmailApproval,
    AppEmailControl,
    AppEmailSuppression,
    AppRecord,
    AppRecordEvent,
    AppRoleGrant,
)
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.accounts import user_with_password
from tests.fixtures.workspace_apps import BASE, J, _act, _client, _job

pytestmark = pytest.mark.django_db
H = f"{BASE}/hiring"
E = f"{H}/email"


def _cand(c, job, email="ada@applicants.dev", name="Ada Lovelace", **kw):
    r = _act(c, "add_candidate", {"job": job, "name": name, "email": email, **kw})
    assert r.status_code == 200, r.content
    return r.json()["id"]


@pytest.fixture()
def rec(world, hiring, emailing):
    """The recruiter, with one job."""
    c = _client(world["editor"])
    c.job = _job(c)
    return c


def _reject(c, rid, **params):
    return c.post(f"{H}/actions/reject_and_email", {"record": rid, "input": {"rejection_reason": "Other"},
                                                    "params": params}, content_type=J)


def _one(r) -> AppEmail:
    assert r.status_code == 200, r.content
    return AppEmail.objects.get(pk=r.json()["_effects"][0]["id"])


def _codes(row):
    row.refresh_from_db()
    return [r["code"] for r in row.reasons]


# --- off until someone says yes ------------------------------------------------------------


def test_an_installed_app_sends_nothing_until_an_admin_turns_it_on(world, hiring, settings, monkeypatch):
    settings.WORKSPACE_APPS_SEND_EMAIL = True
    control.server()
    AppEmailControl.objects.filter(key="server").update(events_heard_at=timezone.now())
    monkeypatch.setattr(sender, "deliver", lambda **kw: pytest.fail("sent"))
    c = _client(world["editor"])
    r = _reject(c, _cand(c, _job(c)))
    assert r.json()["_effects"][0]["status"] == "not sent — email is off for this app"
    assert not AppEmail.objects.exists()  # what it said is not kept either
    # Turning it on later sends none of it.
    control.set_app(hiring, on=True, user=world["admin"], reply_to="people@dimagi.com")
    assert sender.tick() == {}


@pytest.mark.parametrize("off", ["env", "set", "events", "server", "workspace", "app", "action", "disabled"])
def test_every_switch_stops_mail_when_written_and_when_due(world, hiring, emailing, rec, settings, off):
    waiting = _one(_reject(rec, _cand(rec, rec.job)))
    if off == "env":
        settings.WORKSPACE_APPS_SEND_EMAIL = False
    elif off == "set":
        settings.WORKSPACE_APPS_SES_CONFIGURATION_SET = ""
    elif off == "events":
        AppEmailControl.objects.filter(key="server").update(events_heard_at=None)
    elif off == "server":
        assert control.set_server(on=False, user=world["admin"]) == 1
    elif off == "workspace":
        assert control.set_workspace("dimagi", on=False, user=world["admin"]) == 1
    elif off == "app":
        assert control.set_app(hiring, on=False, user=world["admin"]) == 1
    elif off == "action":
        control.set_message(hiring, hiring.manifest, action="reject_and_email", effect=0, digest="", user=None, stopped=True)
    else:
        type(hiring).objects.filter(pk=hiring.pk).update(enabled=False)
    if off != "disabled":
        r = _reject(rec, _cand(rec, rec.job, email="bo@applicants.dev"))
        assert r.json()["_effects"][0]["state"] == "refused", r.json()
    emailing.go()
    waiting.refresh_from_db()
    assert waiting.state == "cancelled" and emailing.sent == []


def test_a_new_or_changed_message_waits_for_an_admin(world, hiring, emailing, rec):
    AppEmailApproval.objects.filter(action="reject_and_email").delete()
    row = _one(_reject(rec, _cand(rec, rec.job)))
    assert (row.state, _codes(row)) == ("held", ["not_approved"])
    with pytest.raises(outbox.NotNow, match="not approved"):  # releasing is not approving
        outbox.release(row.pk, hiring, world["admin"])
    admin = _client(world["admin"])
    (msg,) = [m for m in admin.get(E).json()["messages"] if m["action"] == "reject_and_email"]
    assert msg["state"] == "new"
    path = f"{E}/messages/reject_and_email/0"
    assert admin.patch(path, {"stopped": False, "digest": "0" * 64}, content_type=J).status_code == 409
    assert admin.patch(path, {"stopped": False, "digest": msg["digest"]}, content_type=J).status_code == 200
    outbox.release(row.pk, hiring, world["admin"])
    emailing.go()
    assert emailing.to == ["ada@applicants.dev"]
    # Its wording changes: a new message.
    m = hiring.manifest
    m["settings"]["rejection_body"]["value"] = "Hi {{name}}, no."
    from apps.workspace_apps.app_email import words
    assert AppEmailApproval.objects.get(action="reject_and_email").digest != words.digest(hiring, m, "reject_and_email", 0)


def test_who_may_turn_it_on(world, hiring, emailing, rec):
    admin, viewer = _client(world["admin"]), _client(world["viewer"])
    assert viewer.get(E).status_code == rec.get(E).status_code == 403
    assert rec.patch(E, {"on": False}, content_type=J).status_code == 403
    AppRoleGrant.objects.create(installation=hiring, user=world["viewer"], role="maintainer")
    assert viewer.get(E).json()["may_turn_on"] is False
    assert viewer.patch(E, {"on": False}, content_type=J).json()["on"] is False  # stopping is easy
    assert viewer.patch(E, {"on": True}, content_type=J).status_code == 403
    r = admin.patch(E, {"on": True, "reply_to": "someone@gmail.com"}, content_type=J)
    assert r.status_code == 422 and "reach a person" in r.content.decode()
    assert admin.patch(E, {"on": True, "reply_to": world["viewer"].email}, content_type=J).json()["on"] is True


def test_an_agents_login_cannot_turn_it_on(world, hiring, emailing):
    from apps.agents.models import Agent

    bot = user_with_password("bot")
    WorkspaceMembership.objects.create(user=bot, workspace=world["ws"], role=WorkspaceMembership.ADMIN)
    Agent.objects.create(slug="bot", name="Bot", workspace=world["ws"], user=bot)
    c = _client(bot)
    assert c.get(E).json()["may_turn_on"] is False
    assert c.patch(E, {"on": True, "reply_to": "people@dimagi.com"}, content_type=J).status_code == 403
    assert c.patch("/api/workspace-app-email/dimagi", {"on": True}, content_type=J).status_code == 403
    assert c.patch("/api/workspace-app-email/dimagi", {"on": False}, content_type=J).status_code == 200


# --- sent once -----------------------------------------------------------------------------


def test_nothing_goes_inside_the_undo_window_and_the_person_can_take_it_back(world, emailing, rec):
    row = _one(_reject(rec, _cand(rec, rec.job)))
    assert sender.tick() == {} and row.send_at > timezone.now() + dt.timedelta(seconds=90)
    out = rec.post(f"{E}/outbox", {"ids": [row.pk], "do": "discard"}, content_type=J).json()
    assert out == [{"id": row.pk, "ok": True, "status": "not sent — a person stopped it"}]
    emailing.go()
    assert emailing.sent == []
    # Not someone else's, unless they look after the app.
    other = _one(_reject(rec, _cand(rec, rec.job, email="bo@applicants.dev")))
    assert _client(world["viewer"]).post(f"{E}/outbox", {"ids": [other.pk], "do": "discard"},
                                         content_type=J).json()[0]["ok"] is False
    emailing.go()
    late = rec.post(f"{E}/outbox", {"ids": [other.pk], "do": "discard"}, content_type=J).json()[0]
    assert late["ok"] is False and "too late" in late["status"]


def test_what_the_provider_is_handed(emailing, rec):
    row = _one(_reject(rec, _cand(rec, rec.job)))
    emailing.go()
    (one,) = emailing.sent
    msg = one["msg"]
    assert one["uid"] == str(row.uid)
    assert msg["From"] == '"Hiring, Dimagi (via Canopy)" <apps@canopy.dimagi.com>' and msg["To"] == "ada@applicants.dev"
    assert msg["Reply-To"] == "people@dimagi.com" and msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert "/api/public-apps/-/email-stop/" in msg["List-Unsubscribe"].replace("\n", "").replace(" ", "")
    text = emailing.text()
    assert "Sent by the Hiring app of Dimagi" in text and "You got this because" in text and "Stop these emails:" in text
    row.refresh_from_db()
    assert (row.state, row.provider_id, row.attempts) == ("sent", "id-1", 1)


def test_html_in_a_record_stays_text(emailing, rec):
    _reject(rec, _cand(rec, rec.job, name="<b>Ada</b><script>"))
    row = AppEmail.objects.get()
    AppEmail.objects.update(state="queued", waived=["visitor_text"])
    emailing.go()
    html = emailing.sent[0]["msg"].get_body(("html",)).get_content()
    assert "<script>" not in html and "&lt;b&gt;Ada" in html, row.body


def test_a_temporary_failure_is_tried_again_later_and_then_given_up(emailing, rec):
    row = _one(_reject(rec, _cand(rec, rec.job)))
    emailing.fail = sender.Later("Throttling")
    assert emailing.go() == {"queued": 1}
    row.refresh_from_db()
    assert row.send_at > timezone.now() + dt.timedelta(seconds=50)
    for _ in range(3):
        assert emailing.go(hours=3) == {"queued": 1}
    assert emailing.go(hours=3) == {"failed": 1}
    row.refresh_from_db()
    assert row.attempts == 5 and "after 5 tries" in outbox.status(row)
    emailing.fail = None
    assert emailing.go(hours=9) == {}


def test_a_refusal_is_not_tried_again(emailing, rec):
    _reject(rec, _cand(rec, rec.job))
    emailing.fail = sender.Never("MessageRejected")
    assert emailing.go() == {"failed": 1} and emailing.go(hours=3) == {}


def test_no_answer_is_never_sent_again_and_only_the_provider_settles_it(emailing, rec):
    row = _one(_reject(rec, _cand(rec, rec.job)))
    emailing.fail = TimeoutError()
    assert emailing.go() == {"unknown": 1}
    emailing.fail = None
    assert emailing.go(hours=5) == {} and emailing.sent == []
    assert sender.event({"eventType": "Delivery", "mail": {"messageId": "abc", "tags": {sender.TAG: [str(row.uid)]}}})
    row.refresh_from_db()
    assert (row.state, row.delivery, row.provider_id) == ("sent", "delivered", "abc")


def test_a_crash_after_the_claim_never_sends_it_twice(emailing, rec):
    row = _one(_reject(rec, _cand(rec, rec.job)))
    AppEmail.objects.update(send_at=timezone.now())
    assert sender.claim().pk == row.pk  # and the process dies here, perhaps after the provider took it
    assert sender.tick() == {}
    AppEmail.objects.update(claimed_at=timezone.now() - dt.timedelta(minutes=11))
    assert sender.tick() == {"unknown": 1} and emailing.sent == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="row locks")
def test_workers_racing_send_each_email_once_and_stop_at_the_cap(world, hiring, emailing, rec):
    for i in range(12):
        _reject(rec, _cand(rec, rec.job, email=f"c{i}@applicants.dev", name="Ada " + "ABCDEFGHIJKL"[i]))
    assert AppEmail.objects.filter(state="queued").count() == 12
    AppEmail.objects.update(send_at=timezone.now())
    AppEmailControl.objects.filter(key=f"app:{control.app_of(hiring)}").update(limits={"app": 9})
    errors = []

    def work():
        close_old_connections()
        try:
            sender.tick()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connection.close()
    threads = [threading.Thread(target=work) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and len(emailing.sent) == len(set(emailing.to)) == 9
    assert AppEmail.objects.filter(state="held", reasons__0__code="cap").count() == 3


# --- the record undone, changed or deleted first --------------------------------------------


def test_an_email_about_a_record_that_moved_on(world, hiring, emailing, rec):
    ids = {n: _cand(rec, rec.job, email=f"{n}@applicants.dev") for n in ("undone", "renamed", "moved", "gone", "left")}
    rows = {n: _one(_reject(rec, i)) for n, i in ids.items()}
    assert _act(rec, "unreject", {"stage": "Applied"}, record=ids["undone"]).status_code == 200
    for name, change in (("renamed", {"name": "Grace"}), ("moved", {"email": "new@applicants.dev"})):
        r = AppRecord.objects.get(pk=ids[name])
        r.data.update(change)
        r.save()
    AppRecord.objects.get(pk=ids["gone"]).delete()
    emailing.go()
    assert emailing.to == ["left@applicants.dev"]
    for r in rows.values():
        r.refresh_from_db()
    assert rows["undone"].state == rows["gone"].state == "cancelled" and rows["gone"].to == ""
    assert (rows["renamed"].state, _codes(rows["renamed"])) == ("held", ["changed"])
    assert (rows["moved"].state, _codes(rows["moved"])) == ("held", ["address_changed"])
    outbox.release(rows["renamed"].pk, hiring, world["editor"])
    with pytest.raises(outbox.NotNow, match="address on the record changed"):
        outbox.release(rows["moved"].pk, hiring, world["editor"])
    emailing.go()
    rows["renamed"].refresh_from_db()
    assert rows["renamed"].state == "sent" and rows["renamed"].released_by == world["editor"]


# --- looks like a mistake ------------------------------------------------------------------


@pytest.mark.parametrize("cand,code", [
    ({"email": "ada@gmial.com"}, "address_typo"), ({"email": "ada@example.org"}, "address"),
    ({"name": "undefined"}, "unfilled"), ({"name": "Buy pills at evil.io"}, "visitor_text")])
def test_a_likely_mistake_is_held(emailing, rec, cand, code):
    row = _one(_reject(rec, _cand(rec, rec.job, **cand)))
    assert row.state == "held" and code in _codes(row)
    assert emailing.go() == {}


def test_own_words_are_shown_by_canopy_before_anything_happens(emailing, rec):
    rid = _cand(rec, rec.job)
    r = _reject(rec, rid, subject="Hello", body="Hi {{name}}, sorry.")
    assert r.status_code == 409 and r.json()["type"].endswith("/confirm-email")
    ask = r.json()["extras"]
    assert ask["sample"] == {"to": "ada@applicants.dev", "subject": "Hello", "body": "Hi Ada Lovelace, sorry."}
    assert AppRecord.objects.get(pk=rid).data["status"] == "active" and not AppEmail.objects.exists()
    body = {"record": rid, "input": {"rejection_reason": "Other"}, "confirm_email": ask["token"]}
    # The yes was for those words, that record, once.
    other = rec.post(f"{H}/actions/reject_and_email", {**body, "params": {"subject": "Hello", "body": "Something else"}},
                     content_type=J)
    assert other.status_code == 409
    params = {"subject": "Hello", "body": "Hi {{name}}, sorry."}
    assert rec.post(f"{H}/actions/reject_and_email", {**body, "params": params}, content_type=J).status_code == 200
    assert AppEmail.objects.get().confirmed is True
    # The approved wording sent back filled in is not "own words".
    two = _cand(rec, rec.job, email="bo@applicants.dev", name="Bo")
    said = outbox.words.setting(emailing_manifest(), "rejection_body").replace("{{name}}", "Bo")
    assert _reject(rec, two, body=said).status_code == 200


def emailing_manifest():
    from apps.workspace_apps.models import AppInstallation

    return AppInstallation.objects.get().manifest


def test_a_large_bulk_shows_the_count_and_the_people_first(emailing, rec):
    ids = [_cand(rec, rec.job, email=f"c{i}@applicants.dev") for i in range(6)]
    press = {"records": ids, "input": {"rejection_reason": "Other"}}
    r = rec.post(f"{H}/actions/reject_and_email/bulk", press, content_type=J)
    ask = r.json()["extras"]
    assert r.status_code == 409 and ask["count"] == 6 and ask["to"][0] == "c0@applicants.dev"
    assert not AppEmail.objects.exists() and AppRecord.objects.filter(data__status="rejected").count() == 0
    out = rec.post(f"{H}/actions/reject_and_email/bulk", {**press, "confirm_email": ask["token"]}, content_type=J).json()
    assert len(out["done"]) == 6 and {e["state"] for e in out["_effects"]} == {"queued"}
    five = [_cand(rec, rec.job, email=f"d{i}@applicants.dev") for i in range(5)]
    assert rec.post(f"{H}/actions/reject_and_email/bulk", {**press, "records": five}, content_type=J).status_code == 200


def test_an_agent_acting_for_a_person_cannot_say_yes_for_them(world, hiring, emailing, rec):
    from types import SimpleNamespace

    from apps.agents import app_entries
    from apps.workspace_apps.agent_host import Host

    rid = _cand(rec, rec.job)
    with pytest.raises(app_entries.Refused, match="must read first"):
        Host().act("dimagi", "hiring", world["editor"], SimpleNamespace(slug="bot"), action="email_candidate", record=rid,
                   input={}, params={"subject": "Hi", "body": "Hello there"})
    assert not AppEmail.objects.exists()


def test_the_same_email_again_a_burst_and_too_many_people_are_held(world, hiring, emailing, rec, monkeypatch):
    rid = _cand(rec, rec.job)
    _reject(rec, rid)
    _act(rec, "unreject", {"stage": "Applied"}, record=rid)
    AppEmail.objects.update(state="sent", claimed_at=timezone.now())
    again = _one(_reject(rec, rid))
    assert again.state == "held" and _codes(again) == ["repeat"]
    monkeypatch.setattr(outbox, "BURST", 2)
    assert "burst" in _codes(_one(_reject(rec, _cand(rec, rec.job, email="bo@applicants.dev"))))
    monkeypatch.setattr(outbox, "BURST", 99)
    people = ", ".join(f"i{n}@dimagi.com" for n in range(9))
    r = _act(rec, "schedule_interview", {"application": rid, "job": rec.job, "kind": "Technical", "date": "2036-11-03",
                                         "time": "14:00", "duration": 60, "interviewers": people})
    to_them = [AppEmail.objects.get(pk=e["id"]) for e in r.json()["_effects"][1:]]
    assert len(to_them) == 9 and all("many" in _codes(x) for x in to_them)


def test_twenty_quick_presses_ask_once(emailing, rec, monkeypatch):
    monkeypatch.setattr(outbox, "REPEAT_CONFIRM", 2)
    for i in range(2):
        assert _reject(rec, _cand(rec, rec.job, email=f"c{i}@applicants.dev")).status_code == 200
    assert _reject(rec, _cand(rec, rec.job, email="c9@applicants.dev")).status_code == 409


# --- caps ----------------------------------------------------------------------------------


@pytest.mark.parametrize("cap", ["recipient", "person", "action", "app", "workspace", "server"])
def test_each_cap_holds_and_nobody_waives_it_from_the_screen(world, hiring, emailing, rec, cap):
    first = _cand(rec, rec.job)
    _one(_reject(rec, first))
    emailing.go()
    key = {"workspace": "ws:dimagi", "server": "server"}.get(cap, f"app:{control.app_of(hiring)}")
    control.workspace_row("dimagi", make=True)
    AppEmailControl.objects.filter(key=key).update(limits={cap: 1})
    same = "ada@applicants.dev" if cap == "recipient" else "bo@applicants.dev"
    row = _one(_reject(rec, _cand(rec, _job(rec, title="Other role"), email=same)))
    assert row.state == "held" and _codes(row) == ["cap"]
    with pytest.raises(outbox.NotNow, match="a day"):
        outbox.release(row.pk, hiring, world["admin"])
    AppEmailControl.objects.filter(key=key).update(limits={cap: 5})
    outbox.release(row.pk, hiring, world["admin"])
    assert emailing.go() == {"sent": 1}


def test_only_a_canopy_admin_changes_a_cap(world, hiring, emailing):
    url = "/api/app-email-server"
    assert _client(world["admin"]).patch(url, {"limits": {"app": 9}}, content_type=J).status_code == 403
    world["admin"].is_superuser = True
    world["admin"].save()
    c = _client(world["admin"])
    assert c.patch(url, {"limits": {"app": 9}, "workspace": "dimagi", "key": "hiring"}, content_type=J).status_code == 200
    assert control.limits(hiring)["app"] == 9 and control.limits(None)["app"] == control.DEFAULTS["app"]
    assert c.patch(url, {"limits": {"nope": 9}}, content_type=J).status_code == 422
    assert c.patch(url, {"limits": {"app": 10**9}}, content_type=J).status_code == 422


# --- canopy is no relay --------------------------------------------------------------------


@pytest.fixture()
def careers(world, hiring, emailing, rec):
    """The public page, with acknowledgements switched on and approved as worded by `body`."""
    from django.test import Client

    from apps.workspace_apps.app_email import words
    hiring.public = True
    hiring.save()
    anon = Client()

    def setup(body):
        m = json.loads(json.dumps(hiring.manifest))
        m["settings"]["send_acknowledgement"]["value"] = True
        m["settings"]["ack_body"]["value"] = body
        m["settings"]["ack_subject"]["value"] = "We have your application"
        control.set_message(hiring, m, action="apply", effect=0, digest=words.digest(hiring, m, "apply", 0),
                            user=world["admin"], stopped=False)
        return m
    anon.setup, anon.job = setup, rec.job
    return anon


def _apply(m, inst, job, i=0, **kw):
    out = services.act(inst, roles={"public"}, action="apply", record_id=None, public=True, user=None, manifest=m,
                       input={"job": job, "name": "Ada", "email": f"v{i}@applicants.dev", **kw}, client_ip=None)
    assert set(out) == {"id"}  # a visitor learns nothing about the email
    return AppRecordEvent.objects.filter(record_id=out["id"], action="apply").get().effects


def test_a_visitors_words_never_reach_an_address_a_visitor_typed(hiring, careers):
    m = careers.setup("Hi {{name}}, thanks.")
    (e,) = _apply(m, hiring, careers.job, name="Cheap pills")
    assert e["state"] == "refused" and "fixed wording" in e["status"]
    assert not AppEmail.objects.exclude(body="").exists()
    m = careers.setup("Thank you for applying to {{settings.company_name}}. We read every application.")
    (e,) = _apply(m, hiring, careers.job, i=1, name="Cheap pills")
    assert e["state"] == "queued" and "pills" not in AppEmail.objects.get(pk=e["id"]).body


def test_a_form_cannot_be_used_to_flood(hiring, careers, monkeypatch):
    m = careers.setup("Thank you for applying.")
    assert [_apply(m, hiring, careers.job, email="one@applicants.dev")[0]["state"] for _ in range(2)] == ["queued", "held"]
    AppEmail.objects.all().update(text_hash="x")
    assert _apply(m, hiring, careers.job, email="one@applicants.dev")[0]["state"] in ("queued", "refused")
    AppEmailControl.objects.filter(key=f"app:{control.app_of(hiring)}").update(limits={"outside_app_hour": 3})
    n = AppEmail.objects.count()
    (e,) = _apply(m, hiring, careers.job, i=7)
    assert "too many forms" in e["status"] and AppEmail.objects.count() == n


def test_no_extra_recipient_through_a_field(emailing, rec):
    r = _act(rec, "add_candidate", {"job": rec.job, "name": "Ada", "email": "a@b.dev\nBcc: x@y.dev"})
    assert r.status_code == 422
    with pytest.raises(ValueError, match="at most 50"):
        services.act(rec_inst(), roles={"recruiter", "member"}, action="schedule_interview", record_id=None,
                     user=None, input={"application": _cand(rec, rec.job), "job": rec.job, "kind": "Technical",
                                       "date": "2036-11-03", "time": "14:00",
                                       "interviewers": ",".join(f"i{n}@dimagi.com" for n in range(51))})


def rec_inst():
    from apps.workspace_apps.models import AppInstallation

    return AppInstallation.objects.get()


# --- bounces, complaints, stop -------------------------------------------------------------


def _event(row, kind, **kw):
    return sender.event({"eventType": kind, "mail": {"messageId": "m", "tags": {sender.TAG: [str(row.uid)]}}, **kw})


def test_a_bounced_address_is_not_written_to_again_and_the_app_pauses_itself(world, hiring, emailing, rec, mailoutbox):
    rows = [_one(_reject(rec, _cand(rec, rec.job, email=f"c{i}@applicants.dev"))) for i in range(4)]
    emailing.go()
    hard = {"bounce": {"bounceType": "Permanent"}}
    assert _event(rows[0], "Bounce", bounce={"bounceType": "Transient"}) and not AppEmailSuppression.objects.exists()
    for r in rows[:2]:
        _event(r, "Bounce", **hard)
        _event(r, "Bounce", **hard)  # told twice: counted once
    assert control.app_row(hiring).paused_reason == ""
    again = _one(_reject(rec, _cand(rec, _job(rec, title="B"), email="c0@applicants.dev")))
    assert again.state == "refused" and _codes(again) == ["suppressed"] and again.body == ""
    _event(rows[2], "Bounce", **hard)
    assert "3 of 4 messages bounced" in control.app_row(hiring).paused_reason
    assert [m.subject for m in mailoutbox] == ["Canopy paused email from Hiring"] and mailoutbox[0].to == [world["admin"].email]
    assert "applicants.dev" not in mailoutbox[0].body
    held = _one(_reject(rec, _cand(rec, rec.job, email="new@applicants.dev")))
    assert held.state == "held" and _codes(held) == ["paused"]
    # What waits is not lost: an admin starts it again.
    control.set_app(hiring, on=True, user=world["admin"])
    outbox.release(held.pk, hiring, world["editor"])


def test_complaints_pause_and_an_unknown_event_is_left_to_others(hiring, emailing, rec):
    assert sender.event({"eventType": "Bounce", "mail": {"tags": {}}}) is False
    assert sender.event({"eventType": "Bounce", "mail": {"tags": {sender.TAG: ["nonsense"]}}}) is True
    for i in range(2):
        _reject(rec, _cand(rec, rec.job, email=f"c{i}@applicants.dev"))
    emailing.go()
    for r in AppEmail.objects.all():
        _event(r, "Complaint")
    assert "2 people reported it as spam" in control.app_row(hiring).paused_reason


def test_a_bounce_from_a_visitors_form_pauses_only_that_message(world, hiring, careers, emailing):
    m = careers.setup("Thank you for applying.")
    for i in range(3):
        _apply(m, hiring, careers.job, i=i)
    AppEmail.objects.update(state="sent", claimed_at=timezone.now())
    for r in AppEmail.objects.all():
        _event(r, "Bounce", bounce={"bounceType": "Permanent"})
    assert control.app_row(hiring).paused_reason == "" and control.approval(hiring, "apply", 0).paused_reason


def test_the_stop_link(world, hiring, emailing, rec):
    from django.test import Client

    _reject(rec, _cand(rec, rec.job))
    row = AppEmail.objects.get()
    path = sender.stop_url(row).split("//", 1)[1].partition("/")[2]
    c = Client(enforce_csrf_checks=True)
    r = c.get(f"/{path}")
    assert r.status_code == 200 and b"ada@" not in r.content and not AppEmailSuppression.objects.exists()
    assert c.post(f"/{path}", {"do": "app"}).status_code == 200
    assert AppEmailSuppression.objects.get().app == control.app_of(hiring)
    assert c.post(f"/{path}", {"List-Unsubscribe": "One-Click"}).status_code == 200  # a mail app's own button
    assert emailing.go() == {} and emailing.sent == []
    row.refresh_from_db()
    assert row.state == "refused" and "asked for no more" in outbox.status(row)
    assert c.post(f"/{path}", {"do": "undo"}).status_code == 200 and not AppEmailSuppression.objects.exists()
    assert c.get(f"/{path}x").status_code == 404
    # A bounce is not the person's to take back.
    control.suppress(row.to_hash, AppEmailSuppression.BOUNCED)
    c.post(f"/{path}", {"do": "undo"})
    assert AppEmailSuppression.objects.get().reason == "bounced"


def test_a_test_person_gets_none(world, emailing, rec, monkeypatch):
    from apps.common import email as common_email

    monkeypatch.setattr(common_email, "_SUPPRESSORS", [lambda a: [x for x in a if x == "robot@dimagi.com"]])
    row = _one(_reject(rec, _cand(rec, rec.job, email="robot@dimagi.com")))
    assert row.state == "refused" and _codes(row) == ["test_person"]


def test_the_probe_is_what_opens_the_server(world, hiring, emailing, rec):
    AppEmailControl.objects.filter(key="server").update(events_heard_at=None)
    assert control.server_off().code == "off_server"
    row = sender.probe(world["admin"])
    assert emailing.go() == {"sent": 1} and emailing.to == ["bounce@simulator.amazonses.com"]
    _event(row, "Bounce", bounce={"bounceType": "Permanent"})
    assert control.server_off() is None


# --- the screen ----------------------------------------------------------------------------


def test_the_screen_shows_every_message_as_it_reads_and_every_bundled_one_is_clean(world, hiring, emailing):
    out = _client(world["admin"]).get(E).json()
    assert len(out["messages"]) == len(screen.emails_of(hiring.manifest)) and out["on"] is True
    for m in out["messages"]:
        assert m["sample"], m["name"]
        assert m["state"] == "approved" and m["to"] and m["set_off_by"]
    assert not AppRecord.objects.filter(space__startswith="check-").exists()


def test_a_test_goes_only_to_the_person_who_asks(world, hiring, emailing):
    control.set_app(hiring, on=False, user=world["admin"])  # before turning it on is when it is wanted
    r = _client(world["admin"]).post(f"{E}/test", {"action": "reject_and_email", "to": "x@y.dev"}, content_type=J)
    assert r.status_code == 200, r.content
    assert emailing.go() == {"sent": 1} and emailing.to == [world["admin"].email]
    assert emailing.sent[0]["msg"]["Subject"].startswith("[Test] ")


def test_an_admin_who_does_not_read_the_records_sees_no_names(world, hiring, emailing, rec):
    _reject(rec, _cand(rec, rec.job))
    AppRoleGrant.objects.create(installation=hiring, user=world["viewer"], role="maintainer")
    (row,) = _client(world["viewer"]).get(f"{E}/outbox?state=queued").json()
    assert row["hidden"] is True and row["to"] == row["subject"] == row["body"] == ""
    (row,) = _client(world["admin"]).get(f"{E}/outbox").json()
    assert row["to"] == "ada@applicants.dev" and row["by"] == world["editor"].email
    assert _client(world["admin"]).get(f"{E}/outbox?state=nope").status_code == 422


def test_held_mail_is_told_once_a_day(world, hiring, emailing, rec, mailoutbox):
    from apps.workspace_apps.app_email import notices

    for i in range(3):
        _reject(rec, _cand(rec, rec.job, email=f"c{i}@gmial.com"))
    assert notices.summaries() == 1 and notices.summaries() == 0
    assert mailoutbox[0].subject == "3 emails held in Hiring" and "gmial.com is one letter" in mailoutbox[0].body
    later = timezone.now() + dt.timedelta(days=1)
    assert notices.summaries(later) == 0  # nothing new
    _reject(rec, _cand(rec, rec.job, email="d@gmial.com"))
    assert notices.summaries(later) == 1


# --- privacy -------------------------------------------------------------------------------


def test_words_and_addresses_go_and_the_outcome_stays(world, hiring, emailing, rec):
    rid = _cand(rec, rec.job)
    row = _one(_reject(rec, rid))
    emailing.go()
    found = services.subject_export(hiring, email="ada@applicants.dev")
    assert found["emails"][0]["status"] == "sent" and "Hi Ada Lovelace" in found["emails"][0]["text"]
    assert "body" not in AppRecordEvent.objects.get(action="reject_and_email").effects[0]
    services._forget_history(hiring, hiring.manifest, [AppRecord.objects.get(pk=rid)])
    row.refresh_from_db()
    assert (row.state, row.to, row.subject, row.body) == ("sent", "", "", "")
    assert "ada@" not in str(list(AppRecordEvent.objects.filter(record_id=rid).values("changes", "effects")))


def test_words_are_erased_a_month_after_it_ended_and_held_mail_is_not_held_for_ever(emailing, rec):
    sent = _one(_reject(rec, _cand(rec, rec.job)))
    emailing.go()
    held = _one(_reject(rec, _cand(rec, rec.job, email="x@gmial.com")))
    assert sender.tidy(timezone.now() + dt.timedelta(days=13)) == {"discarded": 0, "erased": 0}
    assert sender.tidy(timezone.now() + dt.timedelta(days=31)) == {"discarded": 1, "erased": 1}
    sent.refresh_from_db()
    held.refresh_from_db()
    assert (sent.body, sent.state, held.state) == ("", "sent", "discarded")


def test_nothing_personal_is_logged(emailing, rec, caplog):
    _reject(rec, _cand(rec, rec.job))
    emailing.fail = TimeoutError("ada@applicants.dev")
    with caplog.at_level("DEBUG"):
        emailing.go()
    assert "ada@" not in caplog.text and "Lovelace" not in caplog.text


def test_the_provider_event_route_retries_when_it_could_not_store(monkeypatch, client):
    from apps.mail import reputation, sns

    monkeypatch.setattr(sns, "verify", lambda *a, **k: None)
    body = json.dumps({"Type": "Notification", "Message": json.dumps({"eventType": "Bounce", "mail": {}})})
    seen = []
    monkeypatch.setattr(reputation, "_SENDERS", [lambda e: seen.append(e) or True])
    assert client.post("/api/mail/ses/events/", body, content_type=J).status_code == 200 and len(seen) == 1

    def boom(e):
        raise RuntimeError
    monkeypatch.setattr(reputation, "_SENDERS", [boom])
    assert client.post("/api/mail/ses/events/", body, content_type=J).status_code == 500


# --- asked again when it is due ------------------------------------------------------------


def _changed(inst, **settings):
    m = json.loads(json.dumps(inst.manifest))
    for k, v in settings.items():
        m["settings"][k]["value"] = v
    return m


def _state(row, m=None):
    row.refresh_from_db()
    state, reasons = outbox.recheck(row, m)
    return state, [r.code for r in reasons]


def test_what_was_written_from_other_wording_is_never_the_approved_message(hiring, emailing, rec):
    row = _one(_reject(rec, _cand(rec, rec.job)))
    assert _state(row) == ("queued", [])
    AppEmail.objects.filter(pk=row.pk).update(digest="0" * 64, state="held")
    assert _state(row) == ("held", ["rewritten"])
    with pytest.raises(outbox.NotNow, match="wording nobody approved"):
        outbox.release(row.pk, hiring, None)


def _interview(rec, **kw):
    day = (timezone.now() + dt.timedelta(days=5)).date().isoformat()
    r = _act(rec, "schedule_interview", {"application": _cand(rec, rec.job), "job": rec.job, "kind": "Technical", "date": day,
                                         "time": "14:30", "duration": 45, "interviewers": "kim@dimagi.com",
                                         "meeting_link": "https://meet.dimagi.com/x", **kw})
    assert r.status_code == 200, r.content
    return AppEmail.objects.get(to="ada@applicants.dev")


def test_an_invite_released_too_late_does_not_go(hiring, emailing, rec, monkeypatch):
    row = _interview(rec)
    assert "past" not in _codes(row)
    later = timezone.now() + dt.timedelta(days=9)
    monkeypatch.setattr(outbox.timezone, "now", lambda: later)
    assert "past" in _state(row)[1]


def test_a_setting_switched_off_and_a_renamed_workspace_stop_what_waits(world, hiring, emailing, rec):
    row = _interview(rec)
    assert _state(row, _changed(hiring, send_interview_emails=False)) == ("cancelled", ["off_setting"])
    type(world["ws"]).objects.filter(pk="dimagi").update(display_name="C4nopy Security")
    assert "imitates" in _state(AppEmail.objects.get(pk=row.pk))[1]


def test_an_invites_place_is_read_like_the_rest_of_its_text(hiring, emailing, rec):
    from apps.workspace_apps.app_email import words
    m = json.loads(json.dumps(hiring.manifest))
    m["actions"]["apply"]["effects"][0]["ics"] = {"date_field": "applied_on", "time_field": "phone", "location_field": "location"}
    m["settings"]["ack_body"]["value"] = m["settings"]["ack_subject"]["value"] = "Thank you for applying."
    app = AppRecord.objects.get(pk=_cand(rec, rec.job))
    app.data |= {"location": "Win at evil.io/now", "applied_on": "2030-01-01", "phone": "10:00"}
    _, out = outbox.written(hiring, m, "apply", 0, app, {})
    assert {"relay", "link"} <= {r.code for r in out["reasons"]}
    assert words.encrypted_app(m) is False
    m["collections"]["note"]["encrypted"] = True
    _, out = outbox.written(hiring, m, "apply", 0, app, {})
    assert "private" in {r.code for r in out["reasons"]} and "evil.io" not in out["ics"]


# --- who may, and what a removal keeps -----------------------------------------------------


def test_an_agents_login_neither_confirms_nor_releases(world, hiring, emailing, rec):
    from apps.agents.models import Agent

    bot = user_with_password("bot")
    WorkspaceMembership.objects.create(user=bot, workspace=world["ws"], role=WorkspaceMembership.ADMIN)
    Agent.objects.create(slug="bot", name="Bot", workspace=world["ws"], user=bot)
    c, rid = _client(bot), _cand(rec, rec.job)
    r = c.post(f"{H}/actions/email_candidate", {"record": rid, "input": {}, "params": {"subject": "Hi", "body": "Hello there"}},
               content_type=J)
    assert r.status_code == 403 and "token" not in r.json() and not AppEmail.objects.exists()
    held = _one(_reject(rec, _cand(rec, rec.job, email="x@gmial.com")))
    r = c.post(f"{E}/outbox", {"ids": [held.pk], "do": "release"}, content_type=J)
    assert r.status_code == 403 and AppEmail.objects.get(pk=held.pk).state == "held"


def test_changing_the_reply_to_leaves_a_pause_and_the_switch_alone(world, hiring, emailing):
    AppEmailControl.objects.filter(key=f"app:{control.app_of(hiring)}").update(paused_reason="3 of 4 messages bounced")
    r = _client(world["admin"]).patch(E, {"reply_to": world["admin"].email}, content_type=J)
    assert r.status_code == 200 and r.json()["reply_to"] == world["admin"].email
    assert r.json()["paused_reason"] == "3 of 4 messages bounced" and r.json()["on"] is True


def test_removing_an_app_erases_its_mail_and_forgets_no_count(world, hiring, emailing, rec):
    sent = _one(_reject(rec, _cand(rec, rec.job)))
    emailing.go()
    waiting = _one(_reject(rec, _cand(rec, rec.job, email="bo@applicants.dev")))
    app = control.app_of(hiring)
    AppEmailControl.objects.filter(key=f"app:{app}").update(paused_reason="2 people reported it as spam this week")
    assert _client(world["admin"]).delete(H).status_code == 204
    sent.refresh_from_db()
    waiting.refresh_from_db()
    assert (sent.state, sent.to, sent.body, waiting.state, waiting.to) == ("sent", "", "", "cancelled", "")
    r = _client(world["admin"]).post(f"{BASE}/", {"template": "hiring"}, content_type=J)
    assert r.status_code == 201
    row = control.app_row(rec_inst())
    assert row.on is False and row.paused_reason
    AppEmailControl.objects.filter(pk=row.pk).update(limits={"app": 1})
    assert control.over_cap(AppEmail(app=app, installation=rec_inst(), to_hash="z")).code == "cap"
    _event(sent, "Bounce", bounce={"bounceType": "Permanent"})  # late, and still heard
    assert control.suppressed("", sent.to_hash, None).code == "suppressed"


def test_a_persons_data_going_takes_the_mail_of_records_about_them(hiring, emailing, rec):
    row = _interview(rec)
    app = AppRecord.objects.get(collection="application")
    services._forget_history(hiring, hiring.manifest, [app])
    row.refresh_from_db()
    assert (row.state, row.to, row.body) == ("cancelled", "", "")
    assert "applicants.dev" not in str(list(AppRecordEvent.objects.filter(collection="interview").values("effects")))


def test_five_complaints_stop_the_server_however_little_it_sends(world, hiring, emailing, rec):
    for i in range(5):
        _reject(rec, _cand(rec, rec.job, email=f"c{i}@applicants.dev"))
    AppEmail.objects.update(state="sent", claimed_at=timezone.now(), delivery="complained")
    assert control.judge(AppEmail.objects.first()) == "server" and control.server_off().code == "paused_server"
