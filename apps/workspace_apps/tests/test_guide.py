"""The guide an agent reads before changing an app: whole as it always was, or brief, one page or one topic."""
from __future__ import annotations

import json

import pytest

from apps.workspace_apps import guide, services
from tests.fixtures.workspace_apps import BASE, _client


def test_every_part_of_the_contract_is_a_topic_and_none_is_lost():
    parts = guide.topics()
    assert set(guide.CORE) - {"LIMITS"} <= set(parts)
    assert {"SALESFORCE", "GOOGLE DRIVE", "BUNDLE PAGES", "HOST EVENTS", "A WHOLE NEW VERSION"} <= set(parts)
    assert "\n\n".join(parts.values()).split() == guide.CONTRACT.split()


def test_the_brief_contract_names_every_topic_it_leaves_out():
    brief = guide.brief_contract()
    for name, text in guide.topics().items():
        assert (text in brief) == (name in ("START", *guide.CORE))
        assert name == "START" or name in brief
    assert len(brief) < len(guide.CONTRACT) * 0.6


@pytest.mark.django_db
def test_without_asking_for_less_the_answer_is_the_one_agents_read_today(world, hiring):
    got = _client(world["admin"]).get(f"{BASE}/hiring/guide").json()
    assert got["contract"] == guide.CONTRACT and got["manifest"] == json.loads(json.dumps(hiring.manifest))
    assert got["draft"] is None and got["left_out"] == "" and got["page"] is None


@pytest.mark.django_db
def test_the_brief_guide_names_everything_and_carries_no_code(world, hiring):
    c, m = _client(world["admin"]), hiring.manifest
    whole, r = c.get(f"{BASE}/hiring/guide"), c.get(f"{BASE}/hiring/guide?brief=true")
    got = r.json()["manifest"]
    assert len(r.content) < len(whole.content) / 4
    for part in ("collections", "actions", "settings", "roles", "links"):
        assert set(got[part]) == set(m[part])
    for name, coll in m["collections"].items():
        assert set(got["collections"][name]["fields"]) == set(coll["fields"])
        assert {k: f["type"] for k, f in got["collections"][name]["fields"].items()} == {
            k: f["type"] for k, f in coll["fields"].items()}
    assert [p["slug"] for p in got["pages"]] == [p["slug"] for p in m["pages"]]
    assert all("code" not in p and p["code_bytes"] > 0 for p in got["pages"])
    assert got["scenarios"] == [s["name"] for s in m["scenarios"]]
    assert "function View" not in json.dumps(got)
    assert "page=" in r.json()["left_out"]


@pytest.mark.django_db
def test_one_page_and_one_topic_by_name(world, hiring):
    c = _client(world["admin"])
    first = hiring.manifest["pages"][0]
    got = c.get(f"{BASE}/hiring/guide?page={first['slug']}").json()
    assert got["page"]["code"] == first["code"] and got["contract"] == ""
    assert got["manifest"] == {"shared": hiring.manifest["shared"]}
    said = c.get(f"{BASE}/hiring/guide", {"topic": "bundle pages"}).json()
    assert said["contract"].startswith("BUNDLE PAGES:") and said["page"] is None
    assert first["slug"] in c.get(f"{BASE}/hiring/guide?page=nope").json()["detail"]
    assert "HOST EVENTS" in c.get(f"{BASE}/hiring/guide?topic=nope").json()["detail"]


@pytest.mark.django_db
def test_the_guide_shows_an_open_drafts_page_and_only_to_who_may_change_the_app(world, hiring):
    c = _client(world["admin"])
    v = services.start_draft(hiring, user=world["admin"])
    assert c.get(f"{BASE}/hiring/guide?brief=true").json()["draft"] == v.pk
    for q in ("", "?brief=true", "?page=today", "?topic=CODE"):
        assert _client(world["viewer"]).get(f"{BASE}/hiring/guide{q}").status_code in (403, 404)


def test_shared_code_is_sized_in_the_summary_and_sent_with_the_page_that_calls_it():
    m = {"pages": [{"slug": "home", "code": "function View() { return <Row/> }"}], "shared": "function Row() {}",
         "samples": {"salesforce": [{"body": "made up"}]}}
    got = guide.summary(m)
    assert got["shared_bytes"] == 17 and got["samples"] == ["salesforce"] and "Row" not in json.dumps(got)
    page, beside = guide.one_page(m, "home")
    assert page["code"] and beside == {"shared": m["shared"]}
    assert guide.one_page(m, "nope") == (None, {})
