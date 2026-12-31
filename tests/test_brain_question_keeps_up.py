"""A finding never puts to anybody a question that is older than its own words (`judgment.out_of_date`): a repeat that
brings no judgment leaves the question out of date until a run or a restatement says it again."""
from __future__ import annotations

import datetime as dt

import pytest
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


def _emit(run, src, words="The lists are not checked.", judged=None, kind="task", title="Share the lists"):
    out = emit.emit(run, kind=kind, title=title, source_ids=[src], key="lists", judged=judged, body={
        "summary": words, "evidence": [{"source": src, "index": 1, "quote": "permission denied"}]})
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


def _legacy(out, **kw):
    """`out` as it was kept before canopy wrote down when a judgment was said or its words changed."""
    j = {k: v for k, v in out.judgment.items() if k not in (judgment.SAID, judgment.CHANGED)}
    BrainOutput.objects.filter(pk=out.pk).update(judgment=j, **kw)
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
    _legacy(_emit(run, src, judged=_j()))
    nxt, src2 = _next(w, run)
    out = _emit(nxt, src2)
    assert out.seen == 2 and needs.question(out) == OLD
    nxt, src3 = _next(w, nxt)
    assert needs.question(_emit(nxt, src3, title="Send the lists")) == ""        # its title is its words too


def test_a_check_that_only_keeps_it_does_not_vouch_for_the_question(w, moved_on):
    out, _, _ = moved_on
    kept = findings.set_status(out, findings.OPEN, by=w["owner"])
    assert kept.checked_at and judgment.out_of_date(kept)
    taken = findings.set_status(kept, findings.ACCEPTED, by=w["owner"])
    assert _read(w, taken)["needs"] == needs.WORKING and _read(w, taken)["question_out_of_date"]
    done = findings.set_status(taken, findings.DONE, by=w["owner"])
    assert _read(w, done)["question_out_of_date"] is False                      # nothing is asked of a closed one


def test_one_kept_before_this_was_recorded_is_told_by_its_later_repeat(w, moved_on):
    out, _, _ = moved_on
    old = _legacy(out)
    assert judgment.out_of_date(old) and _on_home(w) == []
    # Whoever checked it since the repeat had the question before them.
    assert not judgment.out_of_date(_legacy(old, checked_at=timezone.now()))
    # A system finding was never taken without a judgment, so its question always came with its words.
    assert not judgment.out_of_date(_legacy(old, checked_at=None, kind="finding"))


def test_a_sighting_that_did_not_touch_the_words_says_nothing_of_an_older_one(w):
    run, [src] = start_run(w)
    out = _emit(run, src, judged=_j())
    nxt, _ = _next(w, run)
    BrainRun.objects.filter(pk=nxt.pk).update(subject="another")                # another subject's run rewrites nothing
    old = _legacy(out, sightings=findings.sighted(out.sightings, nxt))
    assert not judgment.out_of_date(old)
    BrainRun.objects.filter(pk=nxt.pk).update(subject=out.subject)
    assert judgment.out_of_date(old)
    dup = BrainOutput.objects.create(capability=w["sys"], kind="task", workspace=w["ws"], subject_type=out.subject_type,
                                     subject=out.subject, title="t", status="duplicate", merged_into=out,
                                     sightings=findings.sighted([], nxt))
    assert dup.pk and not judgment.out_of_date(old)                              # it came with a merge, which keeps the words


def test_a_run_is_told_which_open_findings_ask_a_question(w, moved_on):
    _, run, _ = moved_on
    doc = context.document(run)
    assert [f["asks"] for f in doc["open_findings"]] == [True]
    assert "send its `judgment`" in "\n".join(context.prompt_lines(run, doc=doc))
