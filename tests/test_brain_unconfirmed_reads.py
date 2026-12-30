"""Why a session a learning run was served stayed unconfirmed (`reading.acknowledge`, `BrainRunRead.unconfirmed`): kept
as it happens, told with the run's health, and never the fault of how canopy-web pages a long session."""
from __future__ import annotations

import pytest

from apps.agents.models import Agent
from apps.brain import health, reading, registry, runs, sources, state
from apps.brain.models import BrainRunRead, LearningConsent
from apps.canopy_sessions.models import Message, Session
from tests.fixtures.brain_world import brain_world, member, user
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def w():
    out = brain_world()
    out.pop("session").delete()
    root = user("root")
    root.is_superuser = True
    root.save()
    op = Agent.objects.create(slug="trellis", name="Trellis", owner=out["owner"], workspace=out["ws"],
                              user=user("trellis_login"))
    member(op.user, out["ws"])
    out["pace"] = registry.register(
        slug="pace", name="Pace", purpose_class="individual", purposes=["coach"], output_kinds=["note"],
        operators=[op], entry="/trellis:coach-session", enabled=True, registered_by=root)
    LearningConsent.objects.create(user=out["carol"], classes=["individual"])
    return out


@pytest.fixture(autouse=True)
def small_pages(monkeypatch):
    monkeypatch.setattr(reading, "MAX_CHARS", 100)
    monkeypatch.setattr(reading, "sent_size", lambda row: len(row["text"]))


def _chat(w, title, rows, chars=40):
    s = Session.objects.create(workspace=w["ws"], created_by=w["carol"], origin=Session.ORIGIN_WEB, title=title)
    for i in range(rows):
        Message.objects.create(session=s, role=Message.USER, turn_index=i, plaintext="x" * chars,
                               author={"user_id": w["carol"].pk})
    return sources.for_session(s)


def _run(w):
    return runs.start(w["pace"], subject=w["carol"])


def _row(run, src):
    return BrainRunRead.objects.get(run=run, source=src)


def _why(run):
    return {x["reason"]: x["count"] for x in health.of_run(run)["unconfirmed"]}


def test_a_session_named_beside_a_long_one_s_position_is_the_one_served(w):
    other, long = _chat(w, "other", 1), _chat(w, "long", 5)
    run = _run(w)
    page = reading.read_next(run, source=long.pk)
    assert page["next_index"] is not None
    got = reading.read_next(run, after=page["next_after"], index=page["next_index"], source=other.pk)
    assert [s["source"] for s in got["sources"]] == [other.pk] and got["sources"][0]["messages"][0]["index"] == 0
    assert _row(run, long).received is True


def test_naming_the_long_session_itself_reads_on_in_it(w):
    long = _chat(w, "long", 5)
    run = _run(w)
    page = reading.read_next(run, source=long.pk)
    got = reading.read_next(run, after=page["next_after"], index=page["next_index"], source=long.pk)
    assert [m["index"] for m in got["sources"][0]["messages"]] == [2, 3]


def test_a_named_session_is_refused_past_the_budget_even_beside_a_position(w, monkeypatch):
    other, long = _chat(w, "other", 1), _chat(w, "long", 5)
    run = _run(w)
    page = reading.read_next(run, source=long.pk)
    monkeypatch.setattr(reading.budget, "run_left", lambda run: {"sources": 0, "outputs": 5})
    got = reading.read_next(run, after=page["next_after"], index=page["next_index"], source=other.pk)
    assert got["sources"] == [] and got["budget"]["stopped"] == "sources"


def test_leaving_a_long_session_part_read_still_confirms_its_page(w):
    long = _chat(w, "long", 5)
    run = _run(w)
    page = reading.read_next(run)
    reading.read_next(run, after=page["next_after"])                   # moves on without `index`
    row = _row(run, long)
    assert (row.received, row.received_through, row.unconfirmed) == (True, 1, "")


def test_every_part_of_a_long_session_that_arrived_counts(w):
    long = _chat(w, "long", 80, chars=10)
    run = _run(w)
    after, index = 0, None
    while True:
        page = reading.read_next(run, after=after, index=index)
        after, index = page["next_after"], page["next_index"]
        if page["done"]:
            break
    assert _row(run, long).received_through == 79
    runs.finish(run, ok=True)
    assert not reading.candidates(_run(w)).exists()                    # read to its end: not due again


def test_a_part_that_never_arrived_does_not_count(w):
    long = _chat(w, "long", 5)
    run = _run(w)
    first = reading.read_next(run)
    second = {"after": first["next_after"], "index": first["next_index"]}
    reading.read_next(run, **second)                                   # its answer is lost, so the same is asked again
    reading.read_next(run, **second)
    assert _row(run, long).received_through == 1


def test_a_run_that_never_asks_again_leaves_its_last_page_waiting(w):
    src = _chat(w, "one", 1)
    run = _run(w)
    reading.read_next(run)
    assert _row(run, src).unconfirmed == reading.WAITING and _why(run) == {reading.WAITING: 1}


@pytest.mark.parametrize("case", [reading.RESTARTED, reading.REPEATED, reading.SKIPPED, reading.UNKNOWN])
def test_the_call_that_passed_a_page_by_is_why(w, case):
    a, b, c = (_chat(w, t, 1) for t in "abc")
    run = _run(w)
    first = reading.read_next(run, source=a.pk)
    late = reading.read_next(run, after=first["next_after"], source=c.pk) if case == reading.SKIPPED else None
    lost = reading.read_next(run, after=first["next_after"], source=b.pk)
    sent = {reading.RESTARTED: 0, reading.REPEATED: first["next_after"], reading.UNKNOWN: 987_654,
            reading.SKIPPED: late and late["next_after"]}[case]
    reading.read_next(run, after=sent, limit=0)
    row = _row(run, b)
    assert (row.received, row.unconfirmed) == (False, case)
    reading.read_next(run, after=lost["next_after"], limit=0)          # it was only late: confirming clears it
    row.refresh_from_db()
    assert (row.received, row.unconfirmed) == (True, "") and _why(run) == {}


def test_a_closer_look_carrying_the_position_confirms_the_page(w):
    src = _chat(w, "one", 1)
    run = _run(w)
    page = reading.read_next(run)
    reading.read_whole(run, source=src.pk, after=page["next_after"])
    assert _row(run, src).received is True


def test_a_reread_and_a_read_from_before_reasons_say_so(w):
    src = _chat(w, "one", 1)
    run = _run(w)
    page = reading.read_next(run)
    reading.read_next(run, after=page["next_after"])
    runs.finish(run, ok=True)
    runs.reread(run)
    assert _why(run) == {reading.REREAD: 1}
    BrainRunRead.objects.filter(run=run, source=src).update(unconfirmed="")
    assert _why(run) == {"": 1} and "not recorded" in health.of_run(run)["unconfirmed"][0]["text"]


def test_the_runs_page_and_the_line_people_get_say_why(w):
    _chat(w, "one", 1)
    run = _run(w)
    reading.read_next(run)
    runs.finish(run, ok=True)
    said = health.WHY[reading.WAITING]
    assert said in health.what(health.of_run(run))
    [shown] = [r for r in state.run_page(w["carol"], [w["ws"].pk])["runs"] if r["id"] == run.pk]
    assert shown["unconfirmed"] == [{"reason": reading.WAITING, "count": 1, "text": said}]


def _indexes(page):
    return [(s["source"], [m["index"] for m in s["messages"]]) for s in page["sources"]]


@pytest.mark.parametrize("cited", [False, True])
def test_a_long_session_set_aside_is_read_on_by_name(w, cited):
    other, long = _chat(w, "other", 1), _chat(w, "long", 5)
    run = _run(w)
    first = reading.read_next(run, source=long.pk)
    between = reading.read_next(run, after=first["next_after"], index=first["next_index"], source=other.pk)
    if cited:
        reading.acknowledge(run, sources=[long.pk])                    # what an emit quoting it does
    # The position is the other session's page; the server knows where this one stopped.
    got = reading.read_next(run, after=between["next_after"], source=long.pk)
    assert _indexes(got) == [(long.pk, [2, 3])] and _row(run, other).received is True
    got = reading.read_next(run, after=got["next_after"], index=got["next_index"])
    assert _indexes(got) == [(long.pk, [4])]
    with pytest.raises(reading.NotDueError):                           # read to its end: nothing left to read on
        reading.read_next(run, after=got["next_after"], source=long.pk)
    assert _row(run, long).received_through == 4


def test_a_set_aside_session_reads_on_when_the_budget_of_sessions_is_spent(w, monkeypatch):
    long = _chat(w, "long", 5)
    run = _run(w)
    first = reading.read_next(run, source=long.pk)
    reading.read_next(run, after=first["next_after"], limit=0)
    monkeypatch.setattr(reading.budget, "run_left", lambda run: {"sources": 0, "outputs": 5})
    assert _indexes(reading.read_next(run, source=long.pk)) == [(long.pk, [2, 3])]   # it was counted already


def test_a_set_aside_session_reads_on_from_what_arrived(w):
    long = _chat(w, "long", 5)
    run = _run(w)
    first = reading.read_next(run, source=long.pk)
    assert _indexes(reading.read_next(run, source=long.pk)) == [(long.pk, [0, 1])]   # never shown to have arrived
    reading.read_next(run, after=first["next_after"], index=first["next_index"])     # rows 2 and 3: the answer is lost
    assert _indexes(reading.read_next(run, source=long.pk)) == [(long.pk, [2, 3])]


def test_a_session_left_part_read_is_due_in_the_next_run_from_there(w):
    long = _chat(w, "long", 80, chars=40)
    run = _run(w)
    first = reading.read_next(run, source=long.pk)
    reading.read_next(run, after=first["next_after"], limit=0)
    runs.finish(run, ok=True)
    assert _indexes(reading.read_next(_run(w))) == [(long.pk, [2, 3])]


def test_of_two_reads_sent_at_once_the_run_is_told_which_one_is_unconfirmed(w):
    a, b, c = (_chat(w, t, 1) for t in "abc")
    run = _run(w)
    first = reading.read_next(run, source=a.pk)
    one = reading.read_next(run, after=first["next_after"], source=b.pk)
    two = reading.read_next(run, after=first["next_after"], source=c.pk)     # sent beside `one`, with the same position
    assert two["unconfirmed"] == [b.pk]
    end = reading.read_next(run, after=two["next_after"])
    assert end["done"] is True and end["unconfirmed"] == [b.pk]
    assert reading.read_next(run, after=one["next_after"], limit=0)["unconfirmed"] == []
    assert health.of_run(run)["unreceived"] == 0


def test_a_session_whose_answer_was_lost_is_served_again_by_name(w, monkeypatch):
    a, b = _chat(w, "a", 1), _chat(w, "b", 1)
    run = _run(w)
    first = reading.read_next(run, source=a.pk)
    reading.read_next(run, after=first["next_after"], source=b.pk)            # its answer is lost
    monkeypatch.setattr(reading.budget, "run_left", lambda run: {"sources": 0, "outputs": 5})
    again = reading.read_next(run, after=first["next_after"], source=b.pk)    # it was counted already
    assert _indexes(again) == [(b.pk, [0])] and again["unconfirmed"] == []
    reading.read_next(run, after=again["next_after"], limit=0)
    assert _row(run, b).received is True
    with pytest.raises(reading.NotDueError):                                  # it arrived: not served a third time
        monkeypatch.undo()
        reading.read_next(run, after=again["next_after"], source=b.pk)


def test_a_read_that_ends_in_second_copies_leaves_nothing_due(w, monkeypatch):
    """The copies are not served, and the read still counts as having got past them, so no later run is sent back."""
    src = _chat(w, "twice", 4)
    monkeypatch.setattr(reading.transcript_read, "repeated_rows", lambda session: {2, 3})
    run = _run(w)
    page = reading.read_next(run, source=src.pk)
    assert [m["index"] for m in page["sources"][0]["messages"]] == [0, 1] and page["next_index"] is None
    assert _row(run, src).through == 3
    assert page["sources"][0]["repeats"] == 2


def test_a_session_whose_new_rows_are_all_copies_says_so(w, monkeypatch):
    """Served empty, it looks like a fault unless the page says the rows were copies."""
    src = _chat(w, "all copies", 3)
    monkeypatch.setattr(reading.transcript_read, "repeated_rows", lambda session: {0, 1, 2})
    run = _run(w)
    served = reading.read_next(run, source=src.pk)["sources"][0]
    assert (served["messages"], served["repeats"], served["truncated"]) == ([], 3, False)
    assert _row(run, src).through == 2


def test_a_session_with_no_rows_is_not_due_until_one_arrives(w):
    empty = _chat(w, "its work is kept in another session", 0)
    run = _run(w)
    assert not reading.candidates(run).exists()
    got = reading.read_next(run)
    assert got["sources"] == [] and got["done"] is True
    with pytest.raises(reading.NotDueError):
        reading.read_next(run, source=empty.pk)
    Message.objects.create(session=empty.session, role=Message.USER, turn_index=0, plaintext="hello",
                           author={"user_id": w["carol"].pk})
    assert [s.pk for s in reading.candidates(run)] == [empty.pk]
