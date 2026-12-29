"""An agent's clean-up leaves the sessions people are using (`canopy_sessions.still_in_use`)."""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.canopy_sessions.models import Message, RunnerBinding, Session, SessionParticipant
from apps.contacts.models import Contact
from apps.harness.models import RunnerAdmin, Turn
from tests.fixtures.accounts import logged_in as _as
from tests.token_helpers import pat_client

from .fixtures.session_ownership import _managed_child, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = w  # the shared fixture (tests/fixtures/session_ownership.py)


def _chat(w, *, status=Turn.DONE, ago=timedelta(minutes=20), by=None):
    s = Session.objects.create(workspace=w["ws"], agent=w["ada"], created_by=w["jj"], title="fleet work")
    SessionParticipant.objects.create(session=s, user=w["ada_login"], role=SessionParticipant.EDITOR)
    t = Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="carry on", status=status,
                            idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_user=by or w["jj"])
    Turn.objects.filter(pk=t.pk).update(created_at=timezone.now() - ago)
    return s


def _status(s):
    return Session.objects.get(pk=s.pk).status


def test_an_agents_clean_up_does_not_archive_a_chat_its_person_just_used(w):
    s = _chat(w)
    r = pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{s.pk}/archive")
    assert r.status_code == 409, r.content
    assert "even_if_in_use" in r.json()["detail"]
    assert _status(s) == Session.ACTIVE


def test_nor_closes_one_that_is_working_even_when_nobody_wrote_lately(w):
    s = _chat(w, status=Turn.RUNNING, ago=timedelta(days=2))
    body = pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{s.pk}/close").json()
    assert body["ok"] is False and body["reason"] == "in_use" and "working right now" in body["detail"]
    assert _status(s) == Session.ACTIVE
    assert Turn.objects.get(chat_session=s).status == Turn.RUNNING


def test_a_line_typed_into_its_terminal_counts_as_a_person(w):
    s = _chat(w, ago=timedelta(days=2))
    Message.objects.create(session=s, role=Message.USER, plaintext="one more thing", typed=True, turn_index=5)
    assert pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{s.pk}/archive").status_code == 409


@pytest.mark.parametrize("route", ["archive", "close"])
def test_the_agent_can_still_end_it_when_that_is_what_was_asked(w, route):
    s = _chat(w)
    r = pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{s.pk}/{route}?even_if_in_use=true")
    assert r.status_code == 200 and _status(s) == Session.ARCHIVED


def test_an_old_quiet_chat_and_an_agents_own_work_still_close(w):
    old = _chat(w, ago=timedelta(days=2))
    agents = _chat(w, by=w["ada_login"])
    c = pat_client(w["ada_login"])
    assert c.post(f"/api/canopy-sessions/{old.pk}/close").json()["ok"]
    assert c.post(f"/api/canopy-sessions/{agents.pk}/close").json()["ok"]


def test_a_managed_child_is_its_agents_to_close_even_at_work(w):
    child = _managed_child(w)
    Turn.objects.create(chat_session=child, origin=Turn.ORIGIN_API, prompt="x", status=Turn.RUNNING,
                        idempotency_key=uuid.uuid4().hex)
    assert pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{child.pk}/close").json()["ok"]


def test_an_agent_may_close_the_session_it_speaks_from(w):
    s = _chat(w, status=Turn.RUNNING)
    r = pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{s.pk}/close", HTTP_X_CANOPY_PARENT_SESSION=str(s.pk))
    assert r.json()["ok"], r.content


def test_a_person_is_never_refused(w):
    s = _chat(w, status=Turn.RUNNING)
    assert _as(w["jj"]).post(f"/api/canopy-sessions/{s.pk}/archive").status_code == 200


@pytest.mark.parametrize("known", ["its_record", "its_box"])
def test_a_line_typed_days_ago_and_uploaded_today_is_not_somebody_writing_now(w, known):
    s = _chat(w, ago=timedelta(days=4))
    days_ago = timezone.now() - timedelta(days=3)
    Message.objects.create(session=s, role=Message.USER, plaintext="one more thing", typed=True, turn_index=5,
                           content={"record": {"at": days_ago.isoformat()} if known == "its_record" else {}})
    if known == "its_box":
        RunnerBinding.objects.create(session=s, runner=w["box"], last_interacted_at=days_ago, reported_at=timezone.now())
    assert pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{s.pk}/archive").status_code == 200


def test_a_line_newer_than_its_boxs_last_report_still_counts(w):
    s = _chat(w, ago=timedelta(days=4))
    RunnerBinding.objects.create(session=s, runner=w["box"], last_interacted_at=timezone.now() - timedelta(days=3),
                                 reported_at=timezone.now() - timedelta(seconds=5))
    Message.objects.create(session=s, role=Message.USER, plaintext="back again", typed=True, turn_index=5,
                           content={"record": {"at": "not a time"}})
    assert pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{s.pk}/archive").status_code == 409


def test_closing_it_by_its_machine_is_no_way_round(w):
    s = _chat(w)
    RunnerAdmin.objects.create(runner=w["box"], user=w["ada_login"], granted_by=w["jj"])
    RunnerBinding.objects.create(session=s, runner=w["box"], session_key="k", live_seen_at=timezone.now(),
                                 reported_at=timezone.now(), last_interacted_at=timezone.now())
    url = f"/api/harness/runners/{w['box'].pk}/sessions/{s.pk}/close"
    body = pat_client(w["ada_login"]).post(url).json()
    assert body["ok"] is False and body["reason"] == "in_use" and "even_if_in_use" in body["detail"]
    assert pat_client(w["ada_login"]).post(url + "?even_if_in_use=true").json()["ok"]
    RunnerBinding.objects.filter(session=s).update(close_requested=False)
    assert _as(w["jj"]).post(url).json()["ok"]


@pytest.mark.parametrize("who_wrote", ["a person, still waiting", "a contact, lately"])
def test_a_waiting_message_and_a_contacts_count_too(w, who_wrote):
    s = _chat(w, ago=timedelta(days=4))
    if who_wrote == "a contact, lately":
        said = {"status": Turn.DONE, "initiator_kind": "contact",
                "initiator_contact": Contact.objects.create(workspace=w["ws"], email="x@out.org")}
        ago = timedelta(minutes=5)
    else:
        said, ago = {"status": Turn.QUEUED, "initiator_kind": "user", "initiator_user": w["jj"]}, timedelta(hours=9)
    t = Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="p", idempotency_key="q", **said)
    Turn.objects.filter(pk=t.pk).update(created_at=timezone.now() - ago)
    assert pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{s.pk}/archive").status_code == 409
    t.refresh_from_db()
    assert t.status == said["status"]
