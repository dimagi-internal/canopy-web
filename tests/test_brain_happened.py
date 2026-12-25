"""When a finding happened is the time of what it quotes, not when a run read it (`brain.happened`)."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.brain import happened, sources
from apps.brain.models import BrainOutput
from apps.canopy_sessions.models import Message, Session
from tests.fixtures.accounts import logged_in as _as
from tests.fixtures.brain_world import brain_world
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
NOW = timezone.now()


def _hours(n: int) -> dt.datetime:
    return NOW - dt.timedelta(hours=n)


w = built_once(brain_world)


def _session(w, **hours_ago):
    """A session whose message `i<index>` was written that many hours ago; its source."""
    s = Session.objects.create(workspace=w["ws"], created_by=w["alice"], origin=Session.ORIGIN_WEB)
    for name, ago in hours_ago.items():
        m = Message.objects.create(session=s, turn_index=int(name[1:]), role=Message.USER, plaintext="x")
        Message.objects.filter(pk=m.pk).update(created_at=_hours(ago))
    return sources.for_session(s)


def _finding(w, evidence):
    return BrainOutput.objects.create(capability=w["sys"], kind="finding", workspace=w["ws"], subject_type="system",
                                      subject="acme", title="t", body={"evidence": evidence}, last_seen_at=NOW)


def _e(source, index):
    return {"source": source.pk, "index": index, "quote": "x"}


def test_the_first_message_quoted_in_a_session_and_the_latest_across_sessions(w):
    old, new = _session(w, i64=50, i128=20), _session(w, i64=30, i128=2)
    one, both = _finding(w, [_e(old, 128), _e(old, 64)]), _finding(w, [_e(old, 64), _e(new, 128), _e(new, 64)])
    assert happened.times([one, both]) == {one.pk: _hours(50), both.pk: _hours(30)}


def test_nothing_quoted_or_no_longer_stored_says_nothing_rather_than_when_it_was_read(w):
    src = _session(w, i64=5)
    odd = [_finding(w, e) for e in ([], "no", ["x"], [{"source": "a", "index": 1}], [_e(src, 999)], [_e(src, -1)])]
    assert happened.times(odd) == {}


def test_the_list_says_both_times(w):
    out = _finding(w, [_e(_session(w, i64=26), 64)])
    row = next(o for o in _as(w["owner"]).get("/api/w/acme/brain/outputs/").json() if o["id"] == out.pk)
    assert dt.datetime.fromisoformat(row["happened_at"]) == _hours(26).replace(microsecond=row_us(row))
    assert dt.datetime.fromisoformat(row["last_seen_at"]) > dt.datetime.fromisoformat(row["happened_at"])


def row_us(row) -> int:
    """The response's own microseconds: it may keep fewer digits than the database."""
    return dt.datetime.fromisoformat(row["happened_at"]).microsecond


def test_a_page_costs_the_same_however_many_findings(w, django_assert_num_queries):
    srcs = [_session(w, i64=5) for _ in range(6)]
    outs = [_finding(w, [_e(s, 64)]) for s in srcs]
    with django_assert_num_queries(2):
        assert len(happened.times(outs)) == 6
