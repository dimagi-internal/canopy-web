"""A question asked in a page's panel survives a passkey prompt nobody answered in time.

The turn ends saying approval was not given; the question is kept and asked again, once, as
the person who asked it, when THAT person approves (`host_grants.kept_questions`).
"""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.canopy_sessions.models import Session, SessionParticipant
from apps.canopy_sessions.participants import ensure_participant
from apps.harness.models import Turn
from apps.host_grants import host_gateway, kept_questions
from tests.fixtures import passkey_confirm
from tests.fixtures import site_gateway as sg
from tests.fixtures.accounts import logged_in
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def w():
    w = sg.world()
    ensure_participant(w["session"], w["visitor"], SessionParticipant.OWNER)
    Turn.objects.filter(pk=w["turn"].pk).update(origin="canopy_web_chat", idempotency_key="chat:x:1")
    return w


def _times_out(turn) -> str:
    with mock.patch("apps.realtime.groups.publish"):
        refusal = host_gateway.waited_out(str(turn.pk))
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE, finished_at=timezone.now())
    return refusal.message


def _approve(capture, person, grant):
    """The person confirms `grant` with their passkey, in their own browser."""
    client, key = logged_in(person), passkey_confirm.give_passkey(person)
    url = f"/api/me/host-grants/{grant.pk}/confirm"
    begun = client.post(f"{url}/begin", content_type="application/json")
    assert begun.status_code == 200, begun.content
    with capture(execute=True):
        done = client.post(f"{url}/finish", {"credential": key.get(begun.json()["options"])},
                           content_type="application/json")
    assert done.status_code == 200, done.content


def _asked_again(w):
    return list(Turn.objects.filter(chat_session=w["session"]).exclude(pk=w["turn"].pk))


def test_the_question_runs_by_itself_once_the_person_approves(w, django_capture_on_commit_callbacks):
    grant = sg.grant(w, confirmed_at=None)
    said = _times_out(w["turn"])
    assert "question is kept" in said and "approval was not given" in said
    assert _asked_again(w) == []  # nothing runs before the approval

    _approve(django_capture_on_commit_callbacks, w["visitor"], grant)
    [again] = _asked_again(w)
    assert again.prompt == "which orgs?" and again.initiator_user == w["visitor"]
    assert (again.initiator_kind, again.origin, again.capability) == ("user", "canopy_web_chat", "connect")

    # Once: a second approval asks nothing.
    grant.refresh_from_db()
    with django_capture_on_commit_callbacks(execute=True):
        kept_questions.ask_again_soon(grant)
    assert len(_asked_again(w)) == 1


def test_only_the_persons_own_approval_of_this_page_runs_it(w, django_capture_on_commit_callbacks):
    sg.grant(w, confirmed_at=None)
    _times_out(w["turn"])
    # Another person of the same conversation approves a permission of their own.
    other = User.objects.create_user("other", "other@dimagi.com", "pw")
    ensure_participant(w["session"], other, SessionParticipant.EDITOR)
    theirs = sg.grant(w, user=other, subject="u-other", confirmed_at=None)
    _approve(django_capture_on_commit_callbacks, other, theirs)
    assert _asked_again(w) == []
    # The person approves a permission this conversation does not read through.
    elsewhere = sg.grant(w, scope="other:read", confirmed_at=None, acted=False)
    _approve(django_capture_on_commit_callbacks, w["visitor"], elsewhere)
    assert _asked_again(w) == []


@pytest.mark.parametrize("gone", ["stopped", "old", "asked", "left"])
def test_a_question_that_no_longer_stands_is_not_asked_again(w, gone, django_capture_on_commit_callbacks):
    grant = sg.grant(w, confirmed_at=None)
    _times_out(w["turn"])
    turn = Turn.objects.get(pk=w["turn"].pk)
    if gone == "stopped":
        from apps.host_grants import host_grants
        host_grants.confirm(grant)
        host_grants.revoke(grant)
    elif gone == "old":
        turn.origin_ref[kept_questions.KEPT_KEY] -= timedelta(hours=2).total_seconds()
        turn.save(update_fields=["origin_ref"])
    elif gone == "asked":
        Turn.objects.create(chat_session=w["session"], prompt=turn.prompt, initiator_user=w["visitor"],
                            initiator_kind="user", idempotency_key="chat:x:2", status=Turn.DONE)
    else:
        SessionParticipant.objects.filter(session=w["session"], user=w["visitor"]).delete()
        Session.objects.filter(pk=w["session"].pk).update(created_by=w["owner"])
    before = Turn.objects.count()
    if gone == "stopped":
        with django_capture_on_commit_callbacks(execute=True):
            kept_questions.ask_again_soon(grant)
    else:
        _approve(django_capture_on_commit_callbacks, w["visitor"], grant)
    assert Turn.objects.count() == before


def test_a_sensitive_conversations_question_is_not_kept(w):
    Session.objects.filter(pk=w["session"].pk).update(
        metadata={**w["session"].metadata, "runner_requirements": ["sensitive_data"]})
    assert "ask again" in _times_out(Turn.objects.get(pk=w["turn"].pk))
