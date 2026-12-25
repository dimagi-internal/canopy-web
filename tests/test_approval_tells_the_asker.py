"""The conversation an approval was asked in hears how it ended (apps/approvals/asker.py): once, for a
yes, a no and an expiry, and never into a closed conversation or for a plain withdrawal."""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.approvals import asker, services
from apps.approvals.kinds import REGISTRY, get
from apps.approvals.models import ApprovalRequest
from apps.canopy_sessions.models import Session
from apps.harness.models import Turn
from apps.workspaces.testing import a_user

from .fixtures.session_ownership import w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = w


@pytest.fixture(autouse=True)
def _turns_stay_queued(settings):
    settings.CHAT_STUB_EXECUTOR = False


@pytest.fixture
def asked(w, django_capture_on_commit_callbacks):
    """Ada asks, from jj's chat with her, for a newcomer to be added; and a way to run what follows a commit."""
    a_user("newcomer@dimagi.com")
    with django_capture_on_commit_callbacks(execute=True):
        req, _ = services.create(kind="workspace.member.add", requested_by_agent=w["ada"], session=w["parent"],
                                 params={"workspace": "dimagi", "email": "newcomer@dimagi.com", "role": "editor"})
    return req, lambda: django_capture_on_commit_callbacks(execute=True)


def _told(w):
    return Turn.objects.filter(chat_session=w["parent"], initiator_via=asker.VIA)


def test_an_approval_starts_the_asking_conversation_s_next_turn_once(w, asked):
    req, commit = asked
    assert not _told(w).exists()
    with commit():
        services.decide(req.pk, w["jj"], "approve", comment="welcome them")
    told = _told(w).get()
    assert "Approved by" in told.prompt and "already carried out" in told.prompt and "welcome them" in told.prompt
    assert req.title in told.prompt and f"/approvals/{req.pk}" in told.prompt
    assert (told.initiator_kind, told.initiator_user) == ("system", w["jj"])
    asker.tell_safely(req.pk)
    assert _told(w).count() == 1


def test_a_decline_says_nothing_was_changed(w, asked):
    req, commit = asked
    with commit():
        services.decide(req.pk, w["jj"], "decline", comment="not yet")
    prompt = _told(w).get().prompt
    assert "Declined by" in prompt and "not yet" in prompt and "Nothing was changed" in prompt


def test_an_expiry_is_told_too(w, asked):
    req, commit = asked
    ApprovalRequest.objects.filter(pk=req.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
    with commit():
        assert services.expire_due() == 1
    assert "Expired without a decision" in _told(w).get().prompt


def test_a_request_that_lapsed_says_why_and_not_that_it_ran_out(w, asked, monkeypatch):
    req, commit = asked
    kind = get("workspace.member.add")
    monkeypatch.setattr(type(kind), "lapsed", lambda self, p: "newcomer@dimagi.com is already in dimagi")
    with commit():
        assert services.expire_due() == 1
    req.refresh_from_db()
    assert req.status == ApprovalRequest.EXPIRED
    prompt = _told(w).get().prompt
    assert "because newcomer@dimagi.com is already in dimagi." in prompt and "go on with what was waiting" in prompt
    assert "Expired without a decision" not in prompt


def test_a_withdrawal_is_not_told_but_an_action_taken_directly_is(w, asked):
    req, commit = asked
    with commit():
        services.cancel(req.pk, w["jj"])
    assert not _told(w).exists()
    ApprovalRequest.objects.filter(pk=req.pk).update(status=ApprovalRequest.PENDING)
    with commit():
        services.supersede(req.pk, w["jj"], why="jj added them on the members page.")
    assert "jj added them on the members page." in _told(w).get().prompt


def test_a_closed_conversation_is_not_reopened(w, asked):
    req, commit = asked
    Session.objects.filter(pk=w["parent"].pk).update(status=Session.ARCHIVED)
    with commit():
        services.decide(req.pk, w["jj"], "approve")
    assert not _told(w).exists()


def test_only_acting_as_you_is_not_told(w):
    get("workspace.member.add")  # loads the registry
    assert {slug for slug, kind in REGISTRY.items() if not kind.tells_asker} == {"agent.act_as"}
