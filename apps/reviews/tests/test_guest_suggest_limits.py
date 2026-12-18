"""A review's share link must not be a way to send mail or fill a table.

An anonymous (share-token) suggester is rate limited per address, and past a
smaller mail limit its suggestion is kept but nobody is emailed (no
notification, no cc). A member is exempt from both. Every review keeps at most
`MAX_SUGGESTIONS`. A caller-chosen name reaches a subject as one short line.
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client

from apps.reviews import api as reviews_api
from apps.reviews.models import ReviewRequest
from apps.reviews.notify import NAME_MAX
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.services import ensure_member
from apps.workspaces.testing import a_workspace
from tests.fixtures.accounts import logged_in

pytestmark = pytest.mark.django_db

User = get_user_model()
EDIT = {"edited_scenes": [{"id": "s1", "narration": "Better words."}]}


@pytest.fixture
def review(settings):
    settings.REVIEW_SUGGESTION_NOTIFY_TO = ["ace@dimagi-ai.com"]
    owner = User.objects.create_user(username="owner@dimagi.com", email="owner@dimagi.com")
    ensure_member(a_workspace(), owner, WorkspaceMembership.EDITOR)
    r = ReviewRequest.objects.create(
        owner=owner, run_id="demo-2026-12-18-001", gate="concept_change",
        request_json={"narrative": "A story"}, visibility="link", workspace=a_workspace(),
    )
    r.ensure_share_token()
    return r


def _guest(review, ip="198.51.100.7", **body):
    return Client(REMOTE_ADDR=ip).post(
        f"/api/reviews/{review.id}/suggest/?t={review.share_token}",
        data={"response_json": EDIT, "email": "guest@example.com", **body},
        content_type="application/json",
    )


def test_a_guest_past_the_mail_limit_is_kept_but_nobody_is_emailed(review, monkeypatch):
    monkeypatch.setattr(reviews_api, "GUEST_MAILS_PER_HOUR", 2)
    mail.outbox.clear()
    for _ in range(4):
        assert _guest(review).status_code == 200
    assert len(mail.outbox) == 2
    review.refresh_from_db()
    assert len(review.suggestions_json) == 4


def test_the_mail_limit_counts_per_review_across_addresses(review, monkeypatch):
    monkeypatch.setattr(reviews_api, "GUEST_MAILS_PER_HOUR", 2)
    mail.outbox.clear()
    for i in range(4):
        assert _guest(review, ip=f"198.51.100.{i + 10}").status_code == 200
    assert len(mail.outbox) == 2


def test_a_guest_over_the_rate_limit_is_refused(review, monkeypatch):
    monkeypatch.setattr(reviews_api, "GUEST_SUGGESTS_PER_HOUR", 3)
    codes = [_guest(review).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    # Another address is unaffected.
    assert _guest(review, ip="203.0.113.9").status_code == 200


def test_a_member_is_exempt_from_the_rate_and_mail_limits(review, monkeypatch):
    monkeypatch.setattr(reviews_api, "GUEST_SUGGESTS_PER_HOUR", 1)
    monkeypatch.setattr(reviews_api, "GUEST_MAILS_PER_HOUR", 1)
    member = User.objects.create_user(username="m@dimagi.com", email="m@dimagi.com")
    ensure_member(a_workspace(), member, WorkspaceMembership.EDITOR)
    mail.outbox.clear()
    c = logged_in(member)
    for _ in range(3):
        r = c.post(f"/api/reviews/{review.id}/suggest/", data={"response_json": EDIT},
                   content_type="application/json")
        assert r.status_code == 200, r.content
    assert len(mail.outbox) == 3


def test_a_review_keeps_at_most_max_suggestions(review, monkeypatch):
    monkeypatch.setattr(reviews_api, "MAX_SUGGESTIONS", 2)
    assert [_guest(review).status_code for _ in range(3)] == [200, 200, 409]
    review.refresh_from_db()
    assert len(review.suggestions_json) == 2


def test_a_guests_name_reaches_the_subject_as_one_short_line(review):
    mail.outbox.clear()
    assert _guest(review, name="Ann\r\nBcc: x@example.com " + "y" * 200).status_code == 200
    subject = mail.outbox[0].subject
    assert "\n" not in subject and "\r" not in subject
    who = subject.split(" suggested edits")[0]
    assert len(who) <= NAME_MAX
