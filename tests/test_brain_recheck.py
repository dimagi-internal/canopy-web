"""A finding is looked at again a month after it happened or was last checked (`brain.recheck`)."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.brain import findings, judgment, recheck, sources
from apps.brain.models import BrainOutput
from apps.canopy_sessions.models import Message, Session
from apps.events.models import Event
from tests.fixtures.accounts import logged_in as _as
from tests.fixtures.brain_world import brain_world
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
NOW = timezone.now()
LIST = "/api/w/acme/brain/outputs/"


def _days(n: int) -> dt.datetime:
    return NOW - dt.timedelta(days=n)


@built_once
def w():
    return brain_world()


def _quoting(w, ago: int) -> dict:
    """A body quoting a message written `ago` days ago."""
    s = Session.objects.create(workspace=w["ws"], created_by=w["alice"], origin=Session.ORIGIN_WEB)
    m = Message.objects.create(session=s, turn_index=64, role=Message.USER, plaintext="x")
    Message.objects.filter(pk=m.pk).update(created_at=_days(ago))
    return {"evidence": [{"source": sources.for_session(s).pk, "index": 64, "quote": "x"}]}


def _finding(w, title="t", *, body=None, read=0, **kw):
    out = BrainOutput.objects.create(capability=w["sys"], kind=kw.pop("kind", "finding"), workspace=w["ws"],
                                     subject_type="system", subject="acme", title=title, body=body or {},
                                     last_seen_at=_days(read), **kw)
    return out


def _listed(w, status="recheck", **q) -> list[str]:
    r = _as(w["owner"]).get(LIST, {"status": status, **q})
    assert r.status_code == 200, r.content
    return [o["title"] for o in r.json()]


def test_it_counts_from_when_it_happened_not_from_when_learning_read_of_it(w):
    _finding(w, "happened long ago, read today", body=_quoting(w, 40), read=0)
    _finding(w, "happened lately", body=_quoting(w, 5), read=0)
    _finding(w, "quotes nothing, read long ago", read=40)
    _finding(w, "quotes nothing, read lately", read=5)
    assert _listed(w) == ["happened long ago, read today", "quotes nothing, read long ago"]


def test_only_what_is_still_live_and_can_go_out_of_date(w):
    for status in ("open", "accepted", "done", "dismissed", "duplicate"):
        _finding(w, status, read=40, status=status)
    _finding(w, "page", kind="contributor_page", read=40)
    _finding(w, "stale", read=40, state=BrainOutput.STALE)
    assert _listed(w) == ["open", "accepted"]


def test_saying_it_still_holds_starts_the_month_again_and_is_logged(w):
    out = _finding(w, "t", body=_quoting(w, 40))
    r = _as(w["owner"]).post(f"{LIST}{out.pk}/status", {"status": "open"}, content_type="application/json")
    assert r.status_code == 200, r.content
    assert (r.json()["status"], r.json()["recheck_due"]) == ("open", False)
    assert _listed(w) == []
    assert Event.objects.filter(kind="output.checked", payload__output=out.pk).count() == 1
    BrainOutput.objects.filter(pk=out.pk).update(checked_at=_days(31))
    assert _listed(w) == ["t"]


def test_a_faded_one_found_still_true_keeps_the_reason_a_person_gave(w):
    out = _finding(w, "t", read=200, status_why="only on laptops")
    findings.set_status(out, "open", by=w["owner"])
    out.refresh_from_db()
    assert (out.status_why, _listed(w)) == ("only on laptops", [])


def test_restating_it_is_a_check_too(w):
    out = _finding(w, "t", body=_quoting(w, 40))
    judgment.restate(out, {"confidence": 0.6, "basis": "read the code today", "stakes": "low", "route": "act",
                           "question": "", "prediction": None, "link": ""})
    assert _listed(w) == []


def test_one_closed_as_done_comes_back_as_news(w):
    """Why the procedure closes with `done`: a dismissed one would swallow the repeat."""
    out = _finding(w, "t", key="k", body=_quoting(w, 40))
    findings.set_status(out, "done", by=w["owner"], refs=[{"kind": "link", "url": "https://example.com/x"}])
    assert _listed(w) == []
    run = BrainRunLike(out)
    assert findings.match(run, kind="finding", key="k", workspace="acme") is None
    assert findings.came_back_of(run, kind="finding", key="k", workspace="acme") == out


class BrainRunLike:
    """The parts of a run `match` reads."""

    def __init__(self, out):
        self.capability_id, self.subject_type, self.subject = out.capability_id, out.subject_type, out.subject
        self.target_id = self.target = None


def test_the_limit_applies_to_the_due_ones(w):
    for i in range(3):
        _finding(w, f"new {i}", read=1)
    _finding(w, "old", read=40)
    assert _listed(w, limit=1) == ["old"]


def test_a_page_costs_the_same_however_many_findings(w, django_assert_num_queries):
    for _ in range(6):
        _finding(w, body=_quoting(w, 40))
    with django_assert_num_queries(3):
        assert len(recheck.due_among(BrainOutput.objects.all(), 100)) == 6
