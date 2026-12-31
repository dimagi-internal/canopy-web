"""A finding never puts to anybody a question that is older than its own words (`judgment.out_of_date`): a repeat that
brings no judgment leaves the question out of date until a run or a restatement says it again."""
from __future__ import annotations

import datetime as dt
import importlib

import pytest
from django.apps import apps
from django.utils import timezone

from apps.brain import context, emit, findings, fixes, judgment, needs, reading, review, targets
from apps.brain.models import BrainOutput, BrainRun
from tests.fixtures.accounts import logged_in as _as
from tests.fixtures.brain_findings import LINES, finding_world, start_run, tied_chat
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
OLD, NEW = "Should the lists wait for the check? I recommend yes.", "Should the lists go out today? I recommend yes."


@built_once
def w():
    out = finding_world()
    out["sys"].output_kinds = ["finding", "task"]
    out["sys"].save()
    return out


def _j(question=OLD, route="owner", **kw):
    return {"confidence": 0.8, "basis": "seen in three sessions", "stakes": "low", "route": route, "question": question,
            "link": "", "stricter": "", "prediction": {
                "claim": "the lists are out", "check_by": (timezone.now().date() + dt.timedelta(days=14)).isoformat()}, **kw}


def _emit(run, src, words="The lists are not checked.", judged=None, kind="task", title="Share the lists", key="lists", **more):
    out = emit.emit(run, kind=kind, title=title, source_ids=[src], key=key, judged=judged, body={
        "summary": words, **more, "evidence": [{"source": src, "index": 1, "quote": "permission denied"}]})
    return BrainOutput.objects.get(pk=out.pk)


def _next(w, run):
    BrainRun.objects.filter(pk=run.pk).update(state=BrainRun.DONE)
    tied_chat(w["ws"], w["bob"], "later", LINES)
    nxt, why = targets.start(w["target"])
    assert nxt is not None, why
    return nxt, reading.read_next(nxt, limit=5)["sources"][0]["source"]


@pytest.fixture()
def moved_on(w):
    """A finding that asks, whose words a later run changed without a judgment; with that run and its source."""
    run, [src] = start_run(w)
    _emit(run, src, judged=_j())
    nxt, src2 = _next(w, run)
    return _emit(nxt, src2, words="The lists were checked and are ready to share."), nxt, src2


def _read(w, out):
    r = _as(w["owner"]).get(f"/api/w/acme/brain/outputs/{out.pk}")
    assert r.status_code == 200, r.content
    return r.json()


def _on_home(w):
    got = _as(w["owner"]).get("/api/me/attention/").json()
    return [r["title"] for r in got["now"] + got["quiet"] if r["kind"] == "learning_question"]


MIGRATION = "apps.brain.migrations.0061_questions_older_than_their_words"


def _migrate():
    importlib.import_module(MIGRATION).mark(apps, None)


def _stored(out, **kw):
    """`out` as it was kept before canopy wrote down what a question was asked of, and then migrated."""
    BrainOutput.objects.filter(pk=out.pk).update(judgment=judgment.shown(out.judgment), **kw)
    _migrate()
    return BrainOutput.objects.get(pk=out.pk)


def test_a_question_older_than_the_words_is_put_to_nobody_and_says_so(w, moved_on):
    out, _, _ = moved_on
    assert out.seen == 2 and "ready to share" in out.body["summary"]
    assert _on_home(w) == [] and review.queue(w["owner"], {"acme"}) == ([], 0)
    got = _read(w, out)
    assert got["question_out_of_date"] is True and got["needs"] == needs.WAIT
    assert got["judgment"]["question"] == OLD                                  # still told, as what it asked


def test_asking_an_agent_carries_no_yes_to_it_and_tells_the_agent_to_ask(w, moved_on):
    out, _, _ = moved_on
    plan = fixes.plan(out, w["owner"])
    assert plan["question"] == "" and not plan["label"].startswith("Yes")
    assert "out of date" in plan["brief"] and "ask" in plan["brief"] and "answered yes" not in plan["brief"]
    with pytest.raises(fixes.FixRefusedError) as e:
        fixes.start(out, user=w["owner"], initiator=None, answers=OLD)
    assert e.value.status == 409


@pytest.mark.parametrize("bring", ["run", "restate"])
def test_whoever_says_it_again_with_a_judgment_puts_it_to_people_again(w, moved_on, bring):
    out, run, src = moved_on
    if bring == "run":
        out = _emit(run, src, words="The lists are ready.", judged=_j(NEW))
    else:
        r = _as(w["owner"]).post(f"/api/w/acme/brain/outputs/{out.pk}/restate", {"judgment": _j(NEW)},
                                 content_type="application/json")
        assert r.status_code == 200, r.content
    got = _read(w, out)
    assert (got["question_out_of_date"], got["needs"]) == (False, needs.ANSWER) and _on_home(w) == [NEW]


def test_a_repeat_s_own_judgment_comes_with_its_words(w):
    run, [src] = start_run(w)
    _emit(run, src, judged=_j())
    nxt, src2 = _next(w, run)
    out = _emit(nxt, src2, words="They are ready.", judged=_j(NEW))
    assert needs.question(out) == NEW and not judgment.out_of_date(out)
    nxt, src3 = _next(w, nxt)
    out = _emit(nxt, src3, words="They went out.", judged=_j("", route="digest"))
    assert needs.question(out) == "" and not judgment.out_of_date(out)          # nothing is asked any more


def test_a_repeat_in_the_same_words_leaves_the_question_standing(w):
    run, [src] = start_run(w)
    _emit(run, src, judged=_j())
    nxt, src2 = _next(w, run)
    out = _emit(nxt, src2)
    assert out.seen == 2 and needs.question(out) == OLD
    nxt, src3 = _next(w, nxt)
    assert needs.question(_emit(nxt, src3, title="Send the lists")) == ""        # its title is its words too


@pytest.mark.parametrize("again", [
    {"words": " the lists are\nNOT checked. "}, {"title": "share the Lists"}, {"severity": "high", "type": "friction"},
    {"done_when": "", "next_steps": []}, {"suggested_fix": None}])
def test_what_changes_no_words_leaves_the_question_standing(w, again):
    run, [src] = start_run(w)
    _emit(run, src, judged=_j(), suggested_fix="Check them.")
    nxt, src2 = _next(w, run)
    assert needs.question(_emit(nxt, src2, **{"suggested_fix": "Check them.", **again})) == OLD


def test_something_new_in_another_field_is_new_words(w):
    run, [src] = start_run(w)
    _emit(run, src, judged=_j())
    nxt, src2 = _next(w, run)
    assert judgment.out_of_date(_emit(nxt, src2, next_steps=["Send them, they are checked"]))


@pytest.mark.parametrize("stored", [False, True])
def test_only_words_or_a_judgment_move_it_never_a_status(w, moved_on, stored):
    out, run, src = moved_on
    out = _stored(out) if stored else out
    assert judgment.out_of_date(out) and _on_home(w) == []
    for status in (findings.OPEN, findings.ACCEPTED, findings.OPEN, findings.DONE, findings.OPEN, findings.DISMISSED, findings.OPEN):
        out = findings.set_status(out, status, by=w["owner"])
        assert judgment.out_of_date(out), status
        assert _read(w, out)["question_out_of_date"] is (status in findings.FOLDS_INTO), status
    assert _on_home(w) == []
    nxt, src = _next(w, run)
    assert judgment.out_of_date(_emit(nxt, src, words="The lists were checked and are ready to share."))
    nxt, src = _next(w, nxt)
    # Back to the words it was asked of, which are known only when canopy wrote them down.
    assert judgment.out_of_date(_emit(nxt, src)) is stored


def test_the_fixer_s_note_is_not_the_finding_s_words(w):
    run, [src] = start_run(w)
    out = _emit(run, src, judged=_j())
    findings.set_status(out, findings.DONE, by=w["owner"], worth_knowing="It ran twice.")
    findings.set_status(out, findings.OPEN, by=w["owner"])
    nxt, src2 = _next(w, run)
    assert needs.question(_emit(nxt, src2)) == OLD


def test_one_said_again_by_the_run_that_made_it_is_older_too(w):
    run, [src] = start_run(w)
    _emit(run, src, judged=_j())
    out = _emit(run, src, words="They are ready.")
    assert judgment.out_of_date(out) and judgment.out_of_date(_stored(out))


def _restated(w, run, src, **kw):
    out = _emit(run, src, judged=_j(**kw))
    return judgment.restate(out, _j(NEW), body={"summary": "They are ready."})


@pytest.mark.parametrize("again", [{}, {"words": "The lists are not yet checked."}, {"title": "Share the lists soon"}])
@pytest.mark.parametrize("link", ["", "https://github.com/acme/relay/pull/12"])
def test_a_run_s_replaced_judgment_does_not_undo_a_restatement(w, again, link):
    run, [src] = start_run(w)
    _restated(w, run, src)
    out = _emit(run, src, judged=_j(link=link), **again)
    assert needs.question(out) == NEW and out.body["summary"] == "They are ready." and out.judgment["link"] == link
    judgment.restate(out, _j("Shall we send them on Monday?"))
    assert needs.question(_emit(run, src, judged=_j(), **again)) == "Shall we send them on Monday?"


@pytest.mark.parametrize("again", [{}, {"words": "They went out to half of them."}])
def test_what_a_run_newly_asks_after_a_restatement_is_asked(w, again):
    run, [src] = start_run(w)
    _restated(w, run, src)
    assert needs.question(_emit(run, src, judged=_j("Shall we send the rest?"), **again)) == "Shall we send the rest?"


def test_another_run_after_a_restatement_brings_its_own_words_and_question(w):
    run, [src] = start_run(w)
    _restated(w, run, src)
    nxt, src2 = _next(w, run)
    out = _emit(nxt, src2, words="Unchecked again.", judged=_j())
    assert needs.question(out) == OLD and out.body["summary"] == "Unchecked again."


def test_a_judgment_that_asked_nothing_does_not_undo_a_restatement_either(w):
    run, [src] = start_run(w)
    _restated(w, run, src, question="", route="digest")
    assert needs.question(_emit(run, src, words="Not yet.", judged=_j("", route="digest"))) == NEW
    surer = _emit(run, src, words="Settled.", judged=_j("", route="digest", confidence=0.95))
    assert needs.question(surer) == "" and surer.body["summary"] == "Settled."       # it judged anew


def test_a_new_question_with_a_run_s_first_words_is_asked_and_its_old_one_is_not(w):
    run, [src] = start_run(w)
    _emit(run, src, judged=_j())
    _emit(run, src, words="They are ready.")
    assert judgment.out_of_date(_emit(run, src, judged=_j()))                    # the first emit once more
    out = _emit(run, src, judged=_j(NEW))
    assert needs.question(out) == NEW and _on_home(w) == [NEW]


# ---- merged ----

def _twin(run, src, question=NEW):
    return _emit(run, src, words="Ready since Monday.", judged=_j(question), title="Lists are ready", key="ready")


@pytest.mark.parametrize("stored", [False, True])
def test_a_finding_with_an_older_question_asks_the_current_one_of_what_it_absorbs(w, moved_on, stored):
    out, run, src = moved_on
    out = _stored(out) if stored else out
    twin = _twin(run, src)
    kept = findings.merge(out, twin, by=None)
    assert _on_home(w) == [NEW] and _read(w, kept)["judgment"]["question"] == NEW
    assert not {judgment.ASKED_OF, judgment.INSTEAD_OF} & set(_read(w, kept)["judgment"])
    nxt, src2 = _next(w, run)
    assert judgment.out_of_date(_emit(nxt, src2, words="They went out."))       # it is asked of its words like any other
    kept = findings.split(BrainOutput.objects.get(pk=kept.pk), twin, by=w["owner"])
    assert kept.judgment["question"] == OLD and judgment.out_of_date(kept) and _on_home(w) == [NEW]


def test_a_merge_leaves_a_question_that_stands_and_takes_none_that_does_not(w, moved_on):
    out, run, src = moved_on
    twin = _twin(run, src)
    both = findings.merge(twin, out, by=w["owner"])
    assert needs.question(both) == NEW
    other = _emit(run, src, words="A third.", title="Third", key="third", judged=_j("Shall we wait for the third?"))
    assert needs.question(findings.merge(both, other, by=w["owner"])) == NEW


def test_a_merge_with_nothing_current_to_ask_does_not_put_the_old_one_back(w, moved_on):
    out, run, src = moved_on
    twin = _emit(run, src, words="Ready since Monday.", title="Lists are ready", key="ready")
    assert judgment.out_of_date(findings.merge(_stored(out), twin, by=w["owner"])) and _on_home(w) == []


def test_a_dismissed_twin_s_question_is_not_taken(w, moved_on):
    out, run, src = moved_on
    twin = findings.set_status(_twin(run, src), findings.DISMISSED, by=w["owner"])
    assert judgment.out_of_date(findings.merge(out, twin, by=w["owner"]))


def test_one_never_judged_asks_what_it_absorbs(w):
    run, [src] = start_run(w)
    out, twin = _emit(run, src), _twin(run, src)
    kept = findings.merge(out, twin, by=w["owner"])
    assert _on_home(w) == [NEW]
    assert findings.split(kept, twin, by=w["owner"]).judgment == {}


# ---- kept before the words a question was asked of were written down (migration 0061) ----

def test_a_stored_question_is_current_where_a_judgment_shows_or_nothing_rewrote_it(w, moved_on):
    out, _, _ = moved_on
    assert not judgment.out_of_date(_stored(out, kind="finding"))              # never taken without a judgment
    out = _stored(out, kind="task")
    surer = {**judgment.shown(out.judgment), "confidence": 0.9}                 # the repeat's; its prediction is the first's
    BrainOutput.objects.filter(pk=out.pk).update(judgment=surer)
    out.refresh_from_db()
    assert not judgment.out_of_date(_stored(out))


def _seen_again(w, out, run, n=1):
    """`n` later sightings on `out`, as the run it has gave them."""
    rows = list(out.sightings)
    for _ in range(n):
        rows = findings.sighted(rows, run)
    BrainOutput.objects.filter(pk=out.pk).update(sightings=rows)
    return BrainOutput.objects.get(pk=out.pk)


def test_a_stored_question_judged_by_any_of_its_repeats_is_left_as_it_is(w, moved_on):
    out, run, _ = moved_on
    out = _seen_again(w, out, run, 2)
    j = judgment.shown(out.judgment)
    first = j["prediction"]
    for kept in ({"confidence": 0.9}, {"prediction": None}, {"scored": [{**first, "held": True}]},
                 {"prediction": None, "scored": [{**first, "held": True}, {**first, "held": True}]}):
        BrainOutput.objects.filter(pk=out.pk).update(judgment={**j, **kept})
        assert not judgment.out_of_date(_stored(BrainOutput.objects.get(pk=out.pk))), kept
    for kept in ({}, {"prediction": None, "scored": [{**first, "held": True}]}):      # one claim, never judged again
        BrainOutput.objects.filter(pk=out.pk).update(judgment={**j, **kept})
        assert judgment.out_of_date(_stored(BrainOutput.objects.get(pk=out.pk))), kept


@pytest.mark.parametrize("checked_kept", [True, False])                          # `checked_at` is younger than restating
def test_a_stored_question_restated_and_then_repeated_is_left_as_it_is(w, moved_on, checked_kept):
    out, run, src = moved_on
    r = _as(w["owner"]).post(f"/api/w/acme/brain/outputs/{out.pk}/restate", {"judgment": _j(NEW)},
                             content_type="application/json")
    assert r.status_code == 200, r.content
    nxt, src = _next(w, run)
    out = _emit(nxt, src, words="They went out.", judged=_j("Shall we close it?"))
    assert not judgment.out_of_date(_stored(out, **({} if checked_kept else {"checked_at": None})))


def test_a_stored_question_seen_while_done_and_reopened_is_left_as_it_is(w):
    run, [src] = start_run(w)
    out = findings.set_status(_emit(run, src, judged=_j()), findings.DONE, by=w["owner"])
    nxt, _ = _next(w, run)
    out = findings.set_status(_seen_again(w, out, nxt), findings.OPEN, by=w["owner"])
    assert not judgment.out_of_date(_stored(out)) and not judgment.out_of_date(_stored(out, checked_at=None))


@pytest.mark.parametrize("odd", [
    {"prediction": "soon"}, {"prediction": ["soon"]}, {"scored": 3}, {"scored": ["x"]}, {"question": 5}, {"question": ["x"]},
    {"at": "yesterday"}, {"at": "2026-13-45T00:00:00Z"}, {"at": "2099-01-01T00:00:00"}, {"at": 5}, {"at": ["x"]},
    {"run": "first"}, {"run": {"id": 1}}, {"run": 10**30}, {"run": [1]}, {"sightings": "x"}, {"sightings": 7}])
def test_an_odd_row_is_left_as_it_is_and_stops_nothing(w, moved_on, odd):
    out, run, src = moved_on
    twin = _emit(run, src, words="Another.", title="Another", key="another", judged=_j())
    twin = _seen_again(w, twin, run)
    j, rows = judgment.shown(out.judgment), list(out.sightings)
    for k, v in odd.items():
        if k == "sightings":
            rows = v
        elif k in ("at", "run"):
            rows = [rows[0], {**rows[-1], k: v}]
        else:
            j = {**j, k: v}
    BrainOutput.objects.filter(pk=out.pk).update(judgment=j, sightings=rows)
    BrainOutput.objects.filter(pk=twin.pk).update(judgment=judgment.shown(twin.judgment))
    _migrate()
    out.refresh_from_db()
    twin.refresh_from_db()
    assert out.judgment == j and out.sightings == rows and judgment.out_of_date(twin)


def test_the_migration_reads_each_row_again_under_its_lock(w, moved_on, monkeypatch):
    """What was written after the list of rows was read stays: here a restatement."""
    out, _, _ = moved_on
    BrainOutput.objects.filter(pk=out.pk).update(judgment=judgment.shown(out.judgment))
    mig = importlib.import_module(MIGRATION)
    was = mig._mark_one

    def meanwhile(pk, *models):
        judgment.restate(BrainOutput.objects.get(pk=pk), _j(NEW))
        return was(pk, *models)

    monkeypatch.setattr(mig, "_mark_one", meanwhile)
    mig.mark(apps, None)
    out.refresh_from_db()
    assert needs.question(out) == NEW


def test_a_sighting_that_did_not_touch_the_words_says_nothing_of_a_stored_one(w):
    run, [src] = start_run(w)
    out = _emit(run, src, judged=_j())
    nxt, _ = _next(w, run)
    BrainRun.objects.filter(pk=nxt.pk).update(subject="another")                # another subject's run rewrites nothing
    seen = {"sightings": findings.sighted(out.sightings, nxt)}
    assert not judgment.out_of_date(_stored(out, **seen))
    BrainRun.objects.filter(pk=nxt.pk).update(subject=out.subject)
    dup = BrainOutput.objects.create(capability=w["sys"], kind="task", workspace=w["ws"], subject_type=out.subject_type,
                                     subject=out.subject, title="t", status="duplicate", merged_into=out,
                                     sightings=seen["sightings"][-1:])
    assert not judgment.out_of_date(_stored(out, **seen))                       # it came with a merge, which keeps the words
    dup.delete()
    assert judgment.out_of_date(_stored(out, **seen))


def test_a_run_is_told_which_open_findings_ask_a_question(w, moved_on):
    _, run, _ = moved_on
    doc = context.document(run)
    assert [(f["asks"], f["question_out_of_date"]) for f in doc["open_findings"]] == [(OLD, True)]
    told = "\n".join(context.prompt_lines(run, doc=doc))
    assert OLD in told and "OUT OF DATE" in told and "send its `judgment`" in told
    out, run, src = moved_on
    _emit(run, src, words="They are ready.", judged=_j(NEW))
    told = "\n".join(context.prompt_lines(run, doc=context.document(run)))
    assert NEW in told and OLD not in told and "OUT OF DATE" not in told
