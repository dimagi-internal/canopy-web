"""An approved act-as request starts the asking conversation's next turn (apps/approvals/act_as_news.py):
once, only when nothing is running there, and with what the asking turn had, never more."""
from __future__ import annotations

import datetime as dt

import pytest
from django.test import Client
from django.utils import timezone

from apps.approvals import act_as_news
from apps.canopy_sessions import blocked, carry_on, presence
from apps.canopy_sessions.models import Attachment, RunnerBinding, Session
from apps.harness import act_as, claim, dispatch_approval, turn_asker, turn_mode
from apps.harness import initiator as who
from apps.harness.models import ActAsGrant, Turn, TurnModeRule

from tests.access_helpers import editors_run
from tests.token_helpers import bearer_headers

from .test_act_as_you_on_canopy import (
    _agentless_chat,
    _approve,
    _ask,
    _browser,
    _chat_ask,
    _chat_turn,
    _collect,
    _decline,
    _laptop_session,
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


def _auto_chat_asked_from_manual(w, scope="write"):  # noqa: F811
    """Asked from a manual turn, in a conversation whose next canopy turn would run auto."""
    w["hal"].turn_mode = "auto"
    w["hal"].save(update_fields=["turn_mode"])
    session = _chat(w)
    _chat_turn(w, session, status=Turn.DONE)
    Turn.objects.filter(chat_session=session).update(turn_mode="auto")
    first = _chat_turn(w, session)
    Turn.objects.filter(pk=first.pk).update(turn_mode="manual")
    gid = _ask(_login(w, first), scope=scope).json()["id"]
    _end(first)
    return session, gid


def _claim(w):  # noqa: F811
    _as_box(w["box"])
    return claim.claim_next_turn(w["box"])


def _as_box(box):
    box.capabilities = {**(box.capabilities or {}), "sessions": True}
    box.save(update_fields=["capabilities"])


def test_the_follow_up_of_a_reviewed_turn_is_claimed_reviewed_whatever_the_rules_say_by_then(w, approve):  # noqa: F811
    """The rules decide at the claim, so what is true when the message is queued is not enough."""
    from apps.admission.models import AdmissionRule

    session, first, gid = _asked(w, scope="write")
    Turn.objects.filter(pk=first.pk).update(turn_mode="manual")
    approve(gid, "write")
    turn = _news(session).get()
    w["hal"].turn_mode = "auto"
    w["hal"].save(update_fields=["turn_mode"])
    TurnModeRule.objects.create(agent=w["hal"], source="canopy_web_chat", actor="", turn_mode="auto")
    AdmissionRule.objects.create(agent=w["hal"], workspace=w["ws"], action=AdmissionRule.AUTO,
                                 origin="canopy_web_chat", reason="run here")
    claimed = _claim(w)
    assert claimed is not None and claimed.pk == turn.pk
    assert claimed.turn_mode == "manual" and "act-as" in claimed.turn_mode_basis
    again = carry_on.where_it_is(session, source="box", turn=claimed, question=None, key="k")
    assert turn_mode.for_turn(again).mode == "manual", "cut off and carried on, it is held to the same"


def test_a_reviewed_request_in_an_unreviewed_conversation_is_followed_up_reviewed(w, approve):  # noqa: F811
    session, gid = _auto_chat_asked_from_manual(w)
    approve(gid, "write")
    claimed = _claim(w)
    assert claimed.pk == _news(session).get().pk and claimed.turn_mode == "manual"


def test_the_follow_up_of_an_unreviewed_turn_runs_as_that_turn_did(w, approve):  # noqa: F811
    session, first, gid = _asked(w)
    Turn.objects.filter(pk=first.pk).update(turn_mode="auto")
    w["hal"].turn_mode = "auto"
    w["hal"].save(update_fields=["turn_mode"])
    approve(gid)
    assert _claim(w).turn_mode == "auto"


def test_an_unreviewed_turn_the_person_did_not_write_collects_no_reviewed_write(w, approve):  # noqa: F811
    session, gid = _auto_chat_asked_from_manual(w)
    ActAsGrant.objects.filter(pk=gid).update(status=ActAsGrant.APPROVED, scope="write", approved_at=timezone.now(),
                                             expires_at=timezone.now() + dt.timedelta(minutes=9))
    report = _chat_turn(w, session)
    Turn.objects.filter(pk=report.pk).update(turn_mode="auto", origin_ref={"written_by": {"name": "Eva", "agent": "eva"}})
    refused = _collect(_login(w, report), gid)
    assert refused.status_code == 403 and "unreviewed" in refused.json()["detail"]
    old_cli = Client().get(f"/api/me/act-as-requests/{gid}", HTTP_X_CANOPY_CLIENT="canopy-cli/0.2.1",
                           HTTP_ACCEPT="application/json", **bearer_headers(_login(w, report)))
    # Not "approved" with no token, which its releases take for one already handed out: they report this and ask again.
    assert old_cli.status_code == 403 and "still waits" in old_cli.json()["detail"]
    Turn.objects.filter(pk=report.pk).update(turn_mode="manual")
    report.refresh_from_db()
    assert _collect(_login(w, report), gid).status_code == 200


def _reviewed_write(w):  # noqa: F811
    """A write a reviewed turn asked for, approved, in a conversation that now runs unreviewed."""
    session, gid = _auto_chat_asked_from_manual(w)
    ActAsGrant.objects.filter(pk=gid).update(status=ActAsGrant.APPROVED, scope="write", approved_at=timezone.now(),
                                             expires_at=timezone.now() + dt.timedelta(minutes=9))
    return session, gid


@pytest.mark.parametrize("by", ["another agent's message", "another agent", "a schedule", "a colleague's words",
                                "canopy moving it", "canopy carrying on"])
def test_an_unreviewed_turn_someone_else_started_collects_no_reviewed_write(w, by):  # noqa: F811
    session, gid = _reviewed_write(w)
    turn = _chat_turn(w, session)
    login = _login(w, turn)
    for_jj = {"on_behalf_of": {"user_id": w["jj"].pk, "email": w["jj"].email, "agent": "eva", "turn": "t"}}
    Turn.objects.filter(pk=turn.pk).update(turn_mode="auto", **{
        "another agent's message": {"initiator_user": w["eva"].user, "origin": Turn.ORIGIN_API, "origin_ref": for_jj},
        "another agent": {"initiator_kind": who.AGENT, "initiator_user": None, "initiator_agent": "eva",
                          "initiator_assurance": who.INTERNAL, "origin_ref": for_jj},
        "a schedule": {"origin": Turn.ORIGIN_CANOPY_SCHEDULER},
        "a colleague's words": {"initiator_user": w["col"], "origin_ref": for_jj},
        "canopy moving it": {"origin_ref": {"transfer_from": "an old box"}},
        "canopy carrying on": {"origin_ref": {"continues_turn": "t"}},
    }[by])
    assert _collect(login, gid).status_code in (403, 404)
    assert not ActAsGrant.objects.get(pk=gid).token_hash
    # The person's own next message does, unreviewed as it is.
    _end(turn)
    theirs = _chat_turn(w, session)
    Turn.objects.filter(pk=theirs.pk).update(turn_mode="auto")
    assert _collect(_login(w, theirs), gid).status_code == 200


def test_mail_others_were_folded_into_collects_no_reviewed_write(w):  # noqa: F811
    session, gid = _reviewed_write(w)
    turn = _chat_turn(w, session)
    login = _login(w, turn)
    Turn.objects.filter(pk=turn.pk).update(turn_mode="auto", origin_ref={"coalesced_messages": 1})
    assert _collect(login, gid).status_code == 403


@pytest.mark.parametrize("queued_by", ["the person", "another agent"])
def test_a_message_only_waiting_on_a_laptop_says_nothing_of_what_runs_there(w, queued_by):  # noqa: F811
    session, asked_in, login = _laptop_session(w)
    gid = _ask(login, scope="write").json()["id"]
    Turn.objects.filter(chat_session=session).update(turn_mode="manual", status=Turn.DONE)
    ActAsGrant.objects.filter(pk=gid).update(status=ActAsGrant.APPROVED, scope="write", approved_at=timezone.now(),
                                             expires_at=timezone.now() + dt.timedelta(minutes=9))
    eva = {"written_by": {"name": "Eva", "agent": "eva"}}
    running = _turn(w, chat_session=session, claimed_by=asked_in.claimed_by, turn_mode="auto", origin_ref=eva)
    waiting = _turn(w, chat_session=session, claimed_by=None, status=Turn.QUEUED,
                    origin_ref=eva if queued_by == "another agent" else {})
    assert _collect(login, gid).status_code == 403
    # Over, it is still what the laptop last worked on.
    _end(running)
    assert _collect(login, gid).status_code == 403
    Turn.objects.filter(pk=waiting.pk).update(status=Turn.RUNNING, turn_mode="auto", origin_ref={})
    assert _collect(login, gid).status_code == 200


@pytest.mark.parametrize("by,status", [("a report", 403), ("canopy, about it", 200), ("the person", 200)])
def test_a_chat_with_no_agent_collects_its_write_for_the_person_or_the_news_of_it(
        w, attending, approve, by, status):  # noqa: F811
    session, turn, token = _agentless_chat(w)
    gid = _chat_ask(token, scope="write").json()["id"]
    _end(turn)
    approve(gid, "write")
    if by == "canopy, about it":
        then = _news(session).get()
    else:
        then = _turn(w, chat_session=session, origin_ref={
            "written_by": {"name": "Eva", "agent": "eva"}} if by == "a report" else {})
    Turn.objects.filter(pk=then.pk).update(status=Turn.RUNNING, claimed_by=w["box"])
    then.refresh_from_db()
    from apps.harness import caller_tokens
    assert _collect(caller_tokens.mint(then, scoped=True), gid).status_code == status


@pytest.mark.parametrize("theirs", ["the running turn", "the message typed into it"])
def test_a_message_another_agent_typed_into_the_turn_counts(w, theirs):  # noqa: F811
    session, gid = _reviewed_write(w)
    running = _chat_turn(w, session)
    login = _login(w, running)
    typed = _turn(w, chat_session=session, rides_turn=running)
    Turn.objects.filter(pk__in=[running.pk, typed.pk]).update(turn_mode="auto")
    others = typed if theirs == "the running turn" else running
    Turn.objects.filter(pk=others.pk).update(origin_ref={"written_by": {"name": "Eva", "agent": "eva"}})
    assert _collect(login, gid).status_code == 403
    Turn.objects.filter(pk=others.pk).update(origin_ref={})
    assert _collect(login, gid).status_code == 200


def test_the_mode_a_turn_asked_in_is_kept_with_the_request(w):  # noqa: F811
    """The asking turn may be given another mode later: put back in the queue, it is claimed afresh."""
    session = _chat(w)
    first = _chat_turn(w, session)
    Turn.objects.filter(pk=first.pk).update(turn_mode="manual")
    gid = _ask(_login(w, first), scope="write").json()["id"]
    grant = ActAsGrant.objects.get(pk=gid)
    assert grant.asked_in_mode == "manual"
    Turn.objects.filter(pk=first.pk).update(turn_mode="auto")
    assert act_as.asked_under_review(ActAsGrant.objects.get(pk=gid))
    # One made before this was kept is judged by its turn, as it was.
    ActAsGrant.objects.filter(pk=gid).update(asked_in_mode="")
    assert not act_as.asked_under_review(ActAsGrant.objects.get(pk=gid))


@pytest.mark.parametrize("after_it", [None, {"written_by": {"name": "Eva", "agent": "eva"}}, {"transfer_from": "box"}])
@pytest.mark.parametrize("filed_here", [True, False])
def test_asked_unreviewed_it_is_followed_up_reviewed_once_the_persons_newest_turn_is(
        w, approve, after_it, filed_here):  # noqa: F811
    if after_it and not filed_here:
        pytest.skip("only the newest turn may merely name the conversation")
    w["hal"].turn_mode = "auto"
    w["hal"].save(update_fields=["turn_mode"])
    session = _chat(w)
    first = _chat_turn(w, session)
    Turn.objects.filter(pk=first.pk).update(turn_mode="auto")
    gid = _ask(_login(w, first), scope="read").json()["id"]
    _end(first)
    _turn(w, status=Turn.DONE, turn_mode="manual", **(
        {"chat_session": session} if filed_here else {"origin_ref": {"chat_session_id": str(session.pk)}}))
    if after_it:
        _turn(w, chat_session=session, status=Turn.DONE, turn_mode="auto", origin_ref=after_it)
    approve(gid)
    claimed = _claim(w)
    assert claimed.pk == _news(session).get().pk and claimed.turn_mode == "manual"


def test_the_command_line_refused_once_still_gets_the_token_in_the_persons_next_turn(w):  # noqa: F811
    session, gid = _reviewed_write(w)
    cli = {"HTTP_X_CANOPY_CLIENT": "canopy-cli/0.2.1", "HTTP_ACCEPT": "application/json"}
    report = _chat_turn(w, session)
    Turn.objects.filter(pk=report.pk).update(turn_mode="auto", origin_ref={"written_by": {"name": "Eva", "agent": "eva"}})
    first = Client().get(f"/api/me/act-as-requests/{gid}", **cli, **bearer_headers(_login(w, report)))
    assert first.status_code == 403 and "token" not in first.json()
    _end(report)
    theirs = _chat_turn(w, session)
    Turn.objects.filter(pk=theirs.pk).update(turn_mode="auto")
    then = Client().get(f"/api/me/act-as-requests/{gid}", **cli, **bearer_headers(_login(w, theirs)))
    assert then.json()["token"].startswith(act_as.PREFIX)


def test_a_turn_that_names_somebody_elses_conversation_is_no_part_of_it(w):  # noqa: F811
    """`origin_ref.chat_session_id` can come from whoever posted the turn."""
    session = _chat(w)
    theirs = _chat_turn(w, session)
    named = {"origin_ref": {"chat_session_id": str(session.pk)}}
    stranger = _turn(w, by=w["col"], **named)
    assert turn_asker.newest_turn(session.pk) == theirs and act_as.session_of(stranger) is None
    gid = _ask(_login(w, stranger), scope="read").json()["id"]
    assert ActAsGrant.objects.get(pk=gid).login_session_id is None
    own = _turn(w, **named)
    assert turn_asker.newest_turn(session.pk) == own and act_as.session_of(own) == session.pk
    assert act_as.session_of(_turn(w, origin_ref={"chat_session_id": "not an id"})) is None


@pytest.mark.parametrize("started_by", ["a report", "canopy"])
def test_a_laptop_working_on_a_turn_nobody_wrote_collects_no_reviewed_write(w, started_by):  # noqa: F811
    """A laptop's login is the session's: it collects in whatever turn is newest there, one no person asked for
    included, so that turn's own review decides."""
    session, asked_in, login = _laptop_session(w)
    gid = _ask(login, scope="write").json()["id"]
    Turn.objects.filter(chat_session=session).update(turn_mode="manual")
    ActAsGrant.objects.filter(pk=gid).update(status=ActAsGrant.APPROVED, scope="write", approved_at=timezone.now(),
                                             expires_at=timezone.now() + dt.timedelta(minutes=9))
    ref = {"written_by": {"name": "Eva", "agent": "eva"}} if started_by == "a report" else {}
    newest = _turn(w, chat_session=session, claimed_by=asked_in.claimed_by, turn_mode="auto", initiator_kind=who.SYSTEM,
                   initiator_user=None, initiator_via="report_back", assurance="internal", origin_ref=ref)
    refused = _collect(login, gid)
    assert refused.status_code == 403 and "unreviewed" in refused.json()["detail"]
    Turn.objects.filter(pk=newest.pk).update(turn_mode="manual")
    assert _collect(login, gid).status_code == 200


@pytest.mark.parametrize("over", ["stopped", "expired", "collected"])
def test_a_follow_up_with_nothing_left_to_collect_is_not_run(w, approve, over):  # noqa: F811
    session, first, gid = _asked(w)
    approve(gid)
    grant = ActAsGrant.objects.get(pk=gid)
    if over == "stopped":
        act_as.stop(grant, by="person")
    elif over == "expired":
        ActAsGrant.objects.filter(pk=gid).update(expires_at=timezone.now() - dt.timedelta(seconds=1))
    else:
        act_as.collect_token(grant)
    assert _claim(w) is None
    turn = _news(session).get()
    assert turn.status == Turn.CANCELLED and over in turn.result_note


def test_a_callers_copy_of_the_messages_key_stops_no_runner(w):  # noqa: F811
    """The key is read at every claim; a turn that carries a made-up one runs like any other."""
    session = _chat(w)
    turn = _chat_turn(w, session, status=Turn.QUEUED)
    Turn.objects.filter(pk=turn.pk).update(claimed_by=None, origin_ref={act_as.NEWS_OF: ["not an id", 3]})
    assert _claim(w).pk == turn.pk


def test_two_requests_approved_in_one_conversation_are_both_said_once(w, approve):  # noqa: F811
    session = _chat(w)
    first = _chat_turn(w, session)
    login = _login(w, first)
    one = _ask(login, scope="read").json()["id"]
    approve(one)
    two = _ask(login, scope="read").json()["id"]
    approve(two)
    _end(first)
    act_as_news.tell_due()
    act_as_news.tell_due()
    turn = _news(session).get()
    assert one in turn.prompt and two in turn.prompt
    # One of them stopped: the other still has its turn.
    act_as.stop(ActAsGrant.objects.get(pk=one), by="person")
    assert _claim(w).pk == turn.pk


def test_a_request_approved_after_the_others_message_gets_its_own(w, approve):  # noqa: F811
    session, first, one = _asked(w)
    approve(one)
    follow = _news(session).get()
    Turn.objects.filter(pk=follow.pk).update(status=Turn.RUNNING, claimed_by=w["box"], claimed_at=timezone.now())
    follow.refresh_from_db()
    login = _login(w, follow)
    assert _collect(login, one).status_code == 200
    two = _ask(login, scope="read").json()["id"]
    approve(two)
    _end(follow)
    act_as_news.tell_due()
    act_as_news.tell_due()
    assert [two in t.prompt for t in _news(session).order_by("created_at")] == [False, True]


def test_a_message_that_was_never_run_does_not_silence_another_approval(w, approve):  # noqa: F811
    """The first permission is stopped before its message starts; the second was approved meanwhile."""
    session, first, one = _asked(w)
    approve(one)
    two = ActAsGrant.objects.create(
        person=w["jj"], agent=w["hal"], turn=first, login_token_id=1, login_session=session, reason="x",
        requested_scope="read", scope="read", status=ActAsGrant.APPROVED,
        approved_at=ActAsGrant.objects.get(pk=one).approved_at, expires_at=timezone.now() + dt.timedelta(minutes=9),
        request_expires_at=timezone.now() + dt.timedelta(minutes=9))
    act_as.stop(ActAsGrant.objects.get(pk=one), by="person")
    assert _claim(w) is None
    act_as_news.tell_due()
    assert str(two.pk) in _news(session).get(status=Turn.QUEUED).prompt


def test_a_report_since_the_approval_is_not_the_person_writing(w, approve):  # noqa: F811
    """An agent's report starts a turn that says nothing of the approval."""
    session = _chat(w)
    first = _chat_turn(w, session)
    gid = _ask(_login(w, first), scope="read").json()["id"]
    approve(gid)
    _end(first)
    report = _chat_turn(w, session)
    Turn.objects.filter(pk=report.pk).update(origin_ref={"written_by": {"name": "Eva", "agent": "eva"}})
    _end(report)
    act_as_news.tell_due()
    assert _news(session).count() == 1


def _dispatched(w):  # noqa: F811
    """A conversation Eva started with Hal for jj, and Hal's request to act as jj in it."""
    editors_run(w["hal"])
    session = Session.objects.create(workspace=w["ws"], agent=w["hal"], status=Session.ACTIVE, created_by=w["jj"])
    turn = _chat_turn(w, session, by=w["eva"].user)
    Turn.objects.filter(pk=turn.pk).update(origin=Turn.ORIGIN_API, origin_ref={
        "on_behalf_of": {"user_id": w["jj"].pk, "email": w["jj"].email, "agent": "eva", "turn": "t"}})
    turn.refresh_from_db()
    asked = _ask(_login(w, turn), scope="read")
    assert asked.status_code == 201, asked.content
    return session, turn, asked.json()["id"]


def test_a_dispatched_conversation_is_followed_up(w, approve):  # noqa: F811
    session, first, gid = _dispatched(w)
    _end(first)
    approve(gid)
    turn = _news(session).get()
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=w["box"])
    turn.refresh_from_db()
    assert _collect(_login(w, turn), gid).status_code == 200


def test_the_person_writing_in_a_dispatched_conversation_is_enough(w, approve):  # noqa: F811
    session, first, gid = _dispatched(w)
    approve(gid)
    _end(first)
    _end(_chat_turn(w, session))
    act_as_news.tell_due()
    assert not _news().exists()


def test_the_follow_up_answers_a_child_that_was_waiting_for_the_approval(w, approve):  # noqa: F811
    session, first, gid = _dispatched(w)
    session.blocked_at = timezone.now()
    session.save(update_fields=["blocked_at"])
    _end(first)
    assert blocked.is_unanswered(session)
    approve(gid)
    assert not blocked.is_unanswered(session) and not Session.objects.filter(blocked.unanswered_q()).exists()
    # Carrying on after a cut is not a second answer, and neither is a message that never ran.
    turn = _news(session).get()
    Session.objects.filter(pk=session.pk).update(blocked_at=timezone.now())
    session.refresh_from_db()
    carry_on.where_it_is(session, source="box", turn=turn, question=None, key="k")
    assert blocked.is_unanswered(session)


def test_a_follow_up_that_never_ran_answers_nothing(w, approve):  # noqa: F811
    session, first, gid = _dispatched(w)
    Session.objects.filter(pk=session.pk).update(blocked_at=timezone.now())
    session.refresh_from_db()
    _end(first)
    approve(gid)
    act_as.stop(ActAsGrant.objects.get(pk=gid), by="person")
    assert _claim(w) is None
    assert blocked.is_unanswered(session) and Session.objects.filter(blocked.unanswered_q()).exists()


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
