"""Tokenless review read; authenticated-only submit."""
from django.test import Client, override_settings

from apps.reviews.models import ReviewRequest
from apps.workspaces.testing import a_workspace
from tests.fixtures.accounts import owner_who_is_an_editor
from tests.fixtures.built_once import built_once

owner = built_once(owner_who_is_an_editor)


def _review(owner, **kw):
    defaults = dict(
        run_id="demo-2026-06-09-001",
        narrative_slug="demo",
        gate="narrative-agreement",
        request_json={"narrative": "A story"},
        owner=owner,
        workspace=a_workspace(),
    )
    defaults.update(kw)
    return ReviewRequest.objects.create(**defaults)


@override_settings(REQUIRE_AUTH=True)
def test_public_review_read_anonymous(owner):
    r = _review(owner, visibility="link")
    resp = Client().get(f"/api/reviews/{r.id}/")
    assert resp.status_code == 200
    assert resp.json()["id"] == str(r.id)


@override_settings(REQUIRE_AUTH=True)
def test_private_review_404s_anonymous(owner):
    r = _review(owner, visibility="private")
    resp = Client().get(f"/api/reviews/{r.id}/")
    assert resp.status_code in (403, 404)


@override_settings(REQUIRE_AUTH=True)
def test_public_review_submit_blocked_for_anonymous(owner):
    r = _review(owner, visibility="link")
    resp = Client().post(
        f"/api/reviews/{r.id}/submit/",
        data={"response_json": {}},
        content_type="application/json",
    )
    assert resp.status_code in (401, 403)


@override_settings(REQUIRE_AUTH=True)
def test_review_submit_allowed_for_authenticated(owner):
    r = _review(owner, visibility="link")
    client = Client()
    client.force_login(owner)
    resp = client.post(
        f"/api/reviews/{r.id}/submit/",
        data={"response_json": {}},
        content_type="application/json",
    )
    assert resp.status_code == 200


@override_settings(REQUIRE_AUTH=True)
def test_review_submit_rejects_session_caller_without_csrf(owner):
    """auth=None routes get no CSRF check from Ninja — the handler re-runs it."""
    r = _review(owner, visibility="link")
    client = Client(enforce_csrf_checks=True)
    client.force_login(owner)
    resp = client.post(
        f"/api/reviews/{r.id}/submit/",
        data={"response_json": {}},
        content_type="application/json",
    )
    assert resp.status_code == 403
    r.refresh_from_db()
    assert r.status != ReviewRequest.STATUS_RESOLVED


@override_settings(REQUIRE_AUTH=True)
def test_review_submit_allows_session_caller_with_csrf(owner):
    r = _review(owner, visibility="link")
    client = Client(enforce_csrf_checks=True)
    client.force_login(owner)
    # Bootstrap the CSRF cookie the way the SPA does (/api/csrf/).
    client.get("/api/csrf/")
    token = client.cookies["csrftoken"].value
    resp = client.post(
        f"/api/reviews/{r.id}/submit/",
        data={"response_json": {}},
        content_type="application/json",
        headers={"X-CSRFToken": token},
    )
    assert resp.status_code == 200
