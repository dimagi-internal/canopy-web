"""Taking a session out of a finding's count (`brain.uncount`): one that only reviewed it was counted."""
from __future__ import annotations

import json

import pytest
from django.test import Client

from apps.brain import cascade, emit, findings, reading, runs, targets, uncount
from apps.brain.models import BrainOutput, BrainRunRead, OutputLineage
from apps.canopy_sessions.models import Message, Session
from apps.events.models import Event
from tests.fixtures.brain_findings import LINES, finding_world, tied_chat
from tests.fixtures.brain_world import member, user

pytestmark = pytest.mark.django_db
KEY, WHY = "deploy:ecs-role", "it only went through the findings"


@pytest.fixture()
def w():
    return finding_world()


def _run(w, *new):
    """One run that reads a new chat per name in `new` (and nothing else), its sources in that order."""
    made = [tied_chat(w["ws"], w[who], "x", LINES) for who in new]
    run, why = targets.start(w["target"])
    assert run is not None, why
    page = reading.read_next(run, limit=10)
    assert {s["source"] for s in page["sources"]} == {s.pk for s in made}
    return run, made


def _emit(run, *quoted, also=(), key=KEY):
    out = emit.emit(run, kind="finding", title="deploys fail on the ECS role", key=key,
                    source_ids=[s.pk for s in (*quoted, *also)],
                    body={"evidence": [{"source": s.pk, "index": 1, "quote": "permission denied"} for s in quoted]})
    return out


def _done(run):
    runs.finish(run, ok=True)


def _post(who, out, source, **kw):
    c = Client()
    c.force_login(who)
    session = source if isinstance(source, str) else str(source.session_id)
    return c.post(f"/api/w/acme/brain/outputs/{out.pk}/uncount",
                  data=json.dumps({"session_id": session, "why": WHY, **kw}), content_type="application/json")


def _cited(out):
    return set(OutputLineage.objects.filter(output_id=str(out.pk), cited=True).values_list("source_id", flat=True))


@pytest.fixture()
def seen_twice(w):
    """Seen by one run in a real session, then by a second run that cites only a review of it."""
    run, [real] = _run(w, "alice")
    _emit(run, real)
    _done(run)
    run, [review] = _run(w, "bob")
    out = _emit(run, review)
    _done(run)
    assert out.seen == 2
    return out, real, review


def test_a_sighting_with_nothing_else_behind_it_goes(w, seen_twice):
    out, real, review = seen_twice
    first = out.sightings[0]
    r = _post(w["owner"], out, review)
    assert r.status_code == 200, r.content
    got = r.json()
    assert got["changed"] and got["dropped"] == 1 and got["left"] == []
    o = got["output"]
    assert (o["seen"], o["sessions_seen"], o["people_seen"], o["breadth"]) == (1, 1, 1, "single session")
    assert o["sightings"] == [first["at"]] and o["happened_at"] is None and o["body"]["evidence"] == []
    out.refresh_from_db()
    assert out.last_seen_at.isoformat() == first["at"] and _cited(out) == {real.pk}
    assert o["title"] == out.title and o["body"]["uncounted"][0]["why"] == WHY


def test_a_done_finding_stays_done(w, seen_twice):
    out, _, review = seen_twice
    findings.set_status(out, "done", by=w["owner"])
    assert _post(w["owner"], out, review).json()["output"]["status"] == "done"


def test_a_sighting_that_also_quotes_a_real_session_stays(w):
    run, [real, review] = _run(w, "alice", "bob")
    out = _emit(run, real, review)
    got = _post(w["owner"], out, review).json()
    assert got["dropped"] == 0 and got["output"]["seen"] == 1 and got["output"]["breadth"] == "single session"
    assert [x["why"] for x in got["left"]] == ["quotes_another"]
    assert [e["source"] for e in got["output"]["body"]["evidence"]] == [real.pk] and got["output"]["happened_at"]


def test_when_it_cannot_be_told_the_sighting_stays_and_the_answer_says_so(w):
    run, [a, b] = _run(w, "alice", "bob")
    _emit(run, a, b)
    out = _emit(run, b)                                    # it read both, and this one names only `b`
    assert out.seen == 2
    got = _post(w["owner"], out, b).json()
    assert got["dropped"] == 0 and got["output"]["seen"] == 2
    assert [x["why"] for x in got["left"]] == ["may_rest_on_another"] * 2


def test_every_run_that_had_only_that_session_loses_its_sighting(w):
    run, [real] = _run(w, "alice")
    _emit(run, real)
    _done(run)
    run, [review] = _run(w, "bob")
    _emit(run, review)
    out = _emit(run, review)
    assert out.seen == 3
    got = _post(w["owner"], out, review).json()
    assert got["dropped"] == 2 and got["output"]["seen"] == 1


def test_the_order_two_are_taken_out_in_does_not_matter(w):
    run, [real] = _run(w, "alice")
    _emit(run, real)
    _done(run)
    run, [x, y] = _run(w, "bob", "bob")
    out = _emit(run, x, y)
    assert _post(w["owner"], out, x).json()["dropped"] == 0
    assert _post(w["owner"], out, y).json()["dropped"] == 1


def test_taking_it_out_twice_changes_nothing_more(w, seen_twice):
    out, _, review = seen_twice
    _post(w["owner"], out, review)
    again = _post(w["owner"], out, review)
    assert again.status_code == 200 and not again.json()["changed"] and again.json()["output"]["seen"] == 1
    assert Event.objects.filter(kind="output.uncounted").count() == 1


def test_what_it_never_cited_and_its_only_session_are_refused(w):
    run, [real, other] = _run(w, "alice", "bob")
    out = _emit(run, real)
    assert _post(w["owner"], out, other).status_code == 422                     # read, not cited
    assert _post(w["owner"], out, "00000000-0000-4000-8000-000000000000").status_code == 422
    alone = _post(w["owner"], out, real)
    assert alone.status_code == 422 and "dismiss" in alone.json()["detail"]
    assert _post(w["owner"], out, real, why="  ").status_code == 422
    out.refresh_from_db()
    assert out.seen == 1 and _cited(out) == {real.pk}


def test_a_merged_finding_is_taken_from_where_it_went_and_keeps_which_run_saw_it(w):
    run, [real] = _run(w, "alice")
    keep = _emit(run, real)
    _done(run)
    run, [review] = _run(w, "bob")
    dup = _emit(run, review, key="other")
    findings.merge(keep, dup, by=w["owner"])
    refused = _post(w["owner"], dup, review)
    assert refused.status_code == 422 and str(keep.pk) in refused.json()["detail"]
    got = _post(w["owner"], keep, review).json()
    assert got["dropped"] == 1 and got["output"]["seen"] == 1
    assert [e["source"] for e in got["output"]["body"]["evidence"]] == [real.pk]


def test_a_sighting_whose_run_was_not_kept_stays_and_is_named(w, seen_twice):
    out, _, review = seen_twice
    BrainOutput.objects.filter(pk=out.pk).update(sightings=[{"at": s["at"]} for s in out.sightings])
    got = _post(w["owner"], out, review).json()
    assert got["output"]["seen"] == 2
    assert got["left"] == [{"at": out.sightings[1]["at"], "why": "run_unknown"}]     # the first predates the review


def test_a_removal_of_that_session_still_reaches_the_finding(w, seen_twice):
    out, _, review = seen_twice
    _post(w["owner"], out, review)
    Session.objects.filter(pk=review.session_id).update(content_deleted_at=out.created_at)
    cascade.sweep([review.pk])
    out.refresh_from_db()
    assert out.state == BrainOutput.STALE and out.body == {}


def test_a_later_run_cannot_count_the_same_words_again(w, seen_twice):
    out, _, review = seen_twice
    _post(w["owner"], out, review)
    Message.objects.create(session=review.session, role=Message.USER, turn_index=9, plaintext="permission denied again",
                           author={"user_id": w["bob"].pk})
    run, _ = _run(w, "alice")
    BrainRunRead.objects.get_or_create(run=run, source=review, defaults={"through": 9})
    with pytest.raises(emit.EmitRefusedError, match="taken out of its count"):
        _emit(run, review)
    with pytest.raises(emit.EmitRefusedError, match="uncounted"):
        emit.emit(run, kind="finding", title="t", body={"uncounted": []}, source_ids=[review.pk], key="k")
    again = emit.emit(run, kind="finding", title="it came again", key=KEY, source_ids=[review.pk],
                      body={"evidence": [{"source": review.pk, "index": 9, "quote": "permission denied again"}]})
    assert again.pk == out.pk and again.seen == 2 and "uncounted" not in again.body


def test_a_repeat_keeps_the_note_of_what_was_taken_out(w, seen_twice):
    out, _, review = seen_twice
    _post(w["owner"], out, review)
    run, [new] = _run(w, "alice")
    assert _emit(run, new).body["uncounted"][0]["source"] == review.pk


def test_only_the_people_who_set_its_status_may_and_it_is_logged_without_the_words(w, seen_twice):
    out, _, review = seen_twice
    plain = user("plain")
    member(plain, w["ws"])
    assert _post(plain, out, review).status_code in (403, 404)
    assert _post(user("stranger"), out, review).status_code in (403, 404)
    assert _post(w["owner"], out, review).status_code == 200
    logged = Event.objects.get(kind="output.uncounted").payload
    assert (logged["source"], logged["seen_from"], logged["seen_to"]) == (review.pk, 2, 1)
    assert WHY not in json.dumps(logged)


def test_an_aggregate_pattern_never_says_which_sessions_it_came_from(w, seen_twice):
    out, _, review = seen_twice
    out.capability.purpose_class = "aggregate"
    with pytest.raises(uncount.UncountRefusedError, match="aggregate"):
        uncount.uncount(out, review.session_id, why=WHY, by=w["owner"])

