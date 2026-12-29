"""An approved act-as request starts the asking conversation's next turn (apps/approvals/act_as_news.py):
once, only when nothing is running there, and with what the asking turn had, never more."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.approvals import act_as_news
from apps.canopy_sessions import carry_on, presence
from apps.canopy_sessions.models import Attachment, RunnerBinding, Session
from apps.harness import act_as, dispatch_approval, turn_asker
from apps.harness import initiator as who
from apps.harness.models import ActAsGrant, Turn

from .test_act_as_you_on_canopy import (
    _agentless_chat,
    _approve,
    _ask,
    _browser,
    _chat_ask,
    _chat_turn,
    _collect,
    _decline,
    _login,
    _turn,
    attending,  # noqa: F401 — the fixture
    w,  # noqa: F401 — the fixture
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _turns_stay_queued(settings):
    settings.CHAT_STUB_EXECUTOR = False


@pytest.fixture
def approve(w, django_capture_on_commit_callbacks):  # noqa: F811
    def run(gid, scope="read"):
        with django_capture_on_commit_callbacks(execute=True):
            assert _approve(w, gid, scope).status_code == 200
    return run


def _chat(w):  # noqa: F811
    """jj's own chat with Hal."""
    return Session.objects.create(workspace=w["ws"], agent=w["hal"], status=Session.ACTIVE, created_by=w["jj"])


def _end(turn, status=Turn.DONE):
    Turn.objects.filter(pk=turn.pk).update(status=status, finished_at=timezone.now())


def _news(session=None):
    found = Turn.objects.filter(initiator_via=act_as_news.VIA)
    return found.filter(chat_session=session) if session is not None else found


def _asked(w, *, scope="read"):  # noqa: F811
    """Hal asks in jj's chat with it and ends its turn."""
    session = _chat(w)
    first = _chat_turn(w, session)
    gid = _ask(_login(w, first), scope=scope).json()["id"]
    _end(first)
    return session, first, gid


def test_an_approval_starts_the_next_turn_and_it_collects_the_token(w, approve):  # noqa: F811
    session, first, gid = _asked(w)
    approve(gid)
    turn = _news(session).get()
    assert "approved" in turn.prompt and gid in turn.prompt and "collect" in turn.prompt
    assert turn.status == Turn.QUEUED
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=w["box"])
    turn.refresh_from_db()
    assert _collect(_login(w, turn), gid).json()["token"].startswith(act_as.PREFIX)


def test_the_follow_up_is_the_asking_turn_again_with_no_more(w, approve):  # noqa: F811
    session, first, gid = _asked(w)
    Turn.objects.filter(pk=first.pk).update(origin_ref={**(first.origin_ref or {}), "acts_as": "viewer"})
    approve(gid)
    turn = _news(session).get()
    first.refresh_from_db()
    for field in ("initiator_kind", "initiator_user_id", "initiator_assurance", "capability"):
        assert getattr(turn, field) == getattr(first, field), field
    assert turn.origin_ref["acts_as"] == "viewer"
    assert turn.origin_ref["written_by"] == who.BY_CANOPY, "the person did not write it"


def test_the_follow_up_is_nobodys_yes(w, approve, monkeypatch):  # noqa: F811
    """canopy wrote it, so it neither attends a write nor carries the person's approval onward."""
    session, first, gid = _asked(w)
    approve(gid)
    turn = _news(session).get()
    monkeypatch.setattr(presence, "is_present", lambda *a: True)
    assert not act_as.attended_by(turn, w["jj"], live=True)
    assert not act_as.attended_by(turn, w["jj"], live=False)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=w["box"], turn_mode="auto")
    turn.refresh_from_db()
    refused = _ask(_login(w, turn), scope="write")
    assert refused.status_code == 403 and "unreviewed" in refused.json()["detail"]


def test_the_persons_yes_is_not_carried_by_a_turn_canopy_wrote(w, rf, approve):  # noqa: F811
    from ninja.errors import HttpError

    from apps.harness.schemas import TurnIn

    session, first, gid = _asked(w)
    approve(gid)
    turn = _news(session).get()
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=w["box"])
    turn.refresh_from_db()
    request = rf.post("/")
    request.user = w["hal"].user
    setattr(request.user, turn_asker.ATTR, turn_asker.OnBehalf(user=w["jj"], turn=turn, agent=w["hal"]))
    payload = TurnIn(origin="api", prompt="x", idempotency_key="k", agent_slug="eva", approved="send it")
    with pytest.raises(HttpError) as exc:
        dispatch_approval.check(request, payload, agent=w["eva"])
    assert exc.value.status_code == 403 and "did not ask in the turn" in str(exc.value)


def test_a_turn_still_running_hears_it_itself(w, approve):  # noqa: F811
    session = _chat(w)
    first = _chat_turn(w, session)
    login = _login(w, first)
    gid = _ask(login, scope="read").json()["id"]
    approve(gid)
    assert not _news().exists()
    assert _collect(login, gid).status_code == 200
    _end(first)
    act_as_news.tell_due()
    assert not _news().exists(), "it has its token"


def test_a_turn_that_ends_without_collecting_is_followed_up(w, approve):  # noqa: F811
    session = _chat(w)
    first = _chat_turn(w, session)
    gid = _ask(_login(w, first), scope="read").json()["id"]
    approve(gid)
    act_as_news.tell_due()
    assert not _news().exists()
    _end(first)
    act_as_news.tell_due()
    act_as_news.tell_due()
    assert _news(session).count() == 1


@pytest.mark.parametrize("status", [Turn.CANCELLED, Turn.FAILED])
def test_a_turn_stopped_after_the_approval_is_not_started_again(w, approve, status):  # noqa: F811
    session = _chat(w)
    first = _chat_turn(w, session)
    gid = _ask(_login(w, first), scope="read").json()["id"]
    approve(gid)
    _end(first, status)
    act_as_news.tell_due()
    assert not _news().exists()


def test_a_laptop_session_still_working_after_its_turn_is_left_alone(w, approve):  # noqa: F811
    session, first, gid = _asked(w)
    now = timezone.now()
    RunnerBinding.objects.create(session=session, runner=w["box"], session_key="k", agent_status="working",
                                 reported_at=now, live_seen_at=now)
    approve(gid)
    assert not _news().exists()


def test_it_is_said_once_even_after_the_follow_up_ended(w, approve):  # noqa: F811
    session, first, gid = _asked(w)
    approve(gid)
    _end(_news(session).get())
    act_as_news.tell_due()
    assert _news(session).count() == 1


def test_the_person_writing_after_the_approval_is_enough(w, approve):  # noqa: F811
    session = _chat(w)
    first = _chat_turn(w, session)
    gid = _ask(_login(w, first), scope="read").json()["id"]
    approve(gid)
    _end(first)
    _end(_chat_turn(w, session))
    act_as_news.tell_due()
    assert not _news().exists()


def test_a_no_an_expiry_or_a_stop_starts_nothing(w, approve, django_capture_on_commit_callbacks):  # noqa: F811
    session, first, gid = _asked(w)
    with django_capture_on_commit_callbacks(execute=True):
        assert _decline(_browser(w["jj"]), gid).status_code == 200
    _s, _t, stopped = _asked(w)
    act_as.stop(ActAsGrant.objects.get(pk=stopped), by="person")
    _s, _t, late = _asked(w)
    ActAsGrant.objects.filter(pk=late).update(status=ActAsGrant.APPROVED, scope="read", approved_at=timezone.now(),
                                              expires_at=timezone.now() - dt.timedelta(minutes=1))
    for g in (gid, stopped, late):
        act_as_news.tell_safely(g)
    act_as_news.tell_due()
    assert not _news().exists()


def test_a_conversation_someone_else_took_over_hears_nothing(w, approve):  # noqa: F811
    session = _chat(w)
    first = _chat_turn(w, session)
    gid = _ask(_login(w, first), scope="read").json()["id"]
    approve(gid)
    _end(first)
    _chat_turn(w, session, by=w["col"], status=Turn.DONE)
    act_as_news.tell_due()
    assert not _news().exists()


def test_a_closed_conversation_is_not_reopened(w, approve):  # noqa: F811
    session = _chat(w)
    first = _chat_turn(w, session)
    gid = _ask(_login(w, first), scope="read").json()["id"]
    approve(gid)
    _end(first)
    Session.objects.filter(pk=session.pk).update(status=Session.ARCHIVED)
    act_as_news.tell_due()
    assert not _news().exists()


def test_a_person_who_may_no_longer_write_there_starts_nothing(w, approve):  # noqa: F811
    session, first, gid = _asked(w)
    Session.objects.filter(pk=session.pk).update(created_by=w["col"])
    approve(gid)
    assert not _news().exists()


def test_a_request_from_no_conversation_has_nobody_to_tell(w, approve):  # noqa: F811
    turn = _turn(w)
    gid = _ask(_login(w, turn), scope="read").json()["id"]
    approve(gid)
    _end(turn)
    act_as_news.tell_due()
    assert not _news().exists()


def test_a_chat_with_no_agent_carries_on_too(w, attending, approve):  # noqa: F811
    session, turn, token = _agentless_chat(w)
    gid = _chat_ask(token, scope="read").json()["id"]
    _end(turn)
    approve(gid)
    assert _news(session).get().initiator_user == w["jj"]


def test_the_approval_stands_when_the_message_cannot_be_sent(w, approve, monkeypatch):  # noqa: F811
    session, first, gid = _asked(w)

    def broken(*a, **k):
        raise RuntimeError("no")
    monkeypatch.setattr(act_as_news.send_paths, "send_from", broken)
    approve(gid)
    assert ActAsGrant.objects.get(pk=gid).status == ActAsGrant.APPROVED


def test_a_follow_up_carried_on_after_a_cut_is_still_nobodys_yes(w, approve, monkeypatch):  # noqa: F811
    session, first, gid = _asked(w)
    approve(gid)
    turn = _news(session).get()
    _end(turn, Turn.FAILED)
    again = carry_on.where_it_is(session, source="box", turn=turn, question=None, key="k")
    assert who.written_by(again) == who.BY_CANOPY
    assert not act_as.attended_by(again, w["jj"], live=False)


def test_a_turn_reviewed_step_by_step_is_not_followed_up_unreviewed(w, approve):  # noqa: F811
    """Asked from a manual turn, in a conversation whose next canopy turn would run auto."""
    w["hal"].turn_mode = "auto"
    w["hal"].save(update_fields=["turn_mode"])
    session = _chat(w)
    _chat_turn(w, session, status=Turn.DONE)
    Turn.objects.filter(chat_session=session).update(turn_mode="auto")
    first = _chat_turn(w, session)
    Turn.objects.filter(pk=first.pk).update(turn_mode="manual")
    gid = _ask(_login(w, first), scope="write").json()["id"]
    _end(first)
    approve(gid, "write")
    assert not _news().exists()
    assert ActAsGrant.objects.get(pk=gid).status == ActAsGrant.APPROVED


def test_the_persons_unsent_files_stay_theirs(w, approve):  # noqa: F811
    session, first, gid = _asked(w)
    held = Attachment.objects.create(session=session, uploaded_by=w["jj"], filename="draft.pdf",
                                     content_type="application/pdf", size_bytes=1)
    approve(gid)
    assert not _news(session).get().origin_ref.get("attachments")
    held.refresh_from_db()
    assert held.sent_at is None


@pytest.mark.parametrize("asked_as,now_as,runs_as", [
    ("", "viewer", "viewer"), ("viewer", "", "viewer"), ("editor", "viewer", "viewer")])
def test_it_runs_in_the_lower_of_the_two_roles(w, approve, asked_as, now_as, runs_as):  # noqa: F811
    session, first, gid = _asked(w)
    Turn.objects.filter(pk=first.pk).update(origin_ref={**(first.origin_ref or {}), "acts_as": asked_as})
    later = _chat_turn(w, session, status=Turn.DONE)
    Turn.objects.filter(pk=later.pk).update(origin_ref={**(later.origin_ref or {}), "acts_as": now_as})
    approve(gid)
    assert _news(session).get().origin_ref["acts_as"] == runs_as
