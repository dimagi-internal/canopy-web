"""Contract tests for the /api/ddd surface."""
from __future__ import annotations

import pytest

from tests.fixtures.accounts import browser_of_owner

from .factories import make_review, make_user, make_walkthrough
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

BASE = "/api/ddd"


@built_once
def owner(db):
    return make_user()


client = built_once(browser_of_owner)


def test_list_narratives(client, owner):
    make_walkthrough(owner, kind="video", run_id="a-2026-06-01-001", narrative_slug="a")
    make_walkthrough(owner, kind="html", run_id="a-2026-06-02-002", narrative_slug="a")
    resp = client.get(f"{BASE}/narratives/")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert len(body) == 1
    assert body[0]["slug"] == "a"
    assert body[0]["run_count"] == 2


def test_narrative_detail(client, owner):
    # A walkthrough run with no review → one unversioned bucket holding it.
    make_walkthrough(owner, kind="video", run_id="a-2026-06-01-001", narrative_slug="a")
    resp = client.get(f"{BASE}/narratives/a/")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body["slug"] == "a"
    run_ids = [r["run_id"] for v in body["versions"] for r in v["runs"]]
    assert run_ids == ["a-2026-06-01-001"]


def test_narrative_detail_404(client):
    assert client.get(f"{BASE}/narratives/ghost/").status_code == 404


def test_run_package(client, owner):
    rid = "a-2026-06-01-001"
    vid = make_walkthrough(owner, kind="video", run_id=rid, role="hero_video")
    make_walkthrough(owner, kind="html", run_id=rid, role="docs")
    make_review(
        owner,
        run_id=rid,
        request_json={
            "run_id": rid,
            "gate": "narrative-agreement",
            "narrative": "Story line one.",
            "narration": [{"scene": 1, "id": "n1", "text": "x"}],
        },
    )
    resp = client.get(f"{BASE}/runs/{rid}/")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body["video"]["id"] == str(vid.id)
    assert body["documentation"] is not None  # role=docs
    assert body["slides"] is None  # no role=deck slideshow in this run
    assert body["narrative"]["story"] == "Story line one."
    assert body["narrative"]["review_id"]  # deep-links to /review/<id> for editing
    assert len(body["all_artifacts"]) == 2


def test_run_package_404(client):
    assert client.get(f"{BASE}/runs/ghost-2026-01-01-001/").status_code == 404
