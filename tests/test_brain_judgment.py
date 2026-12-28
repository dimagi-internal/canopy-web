"""A finding says how sure it is, what is at stake, what happens next and something that can be checked: the rules of a
judgment, a repeat's, a later run marking a prediction, the scorecard by confidence, and restating an open finding."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from django.test import Client
from django.utils import timezone
from pydantic import ValidationError

from apps.brain import context, emit, findings, judgment, reading, scorecard, targets
from apps.brain.models import BrainOutput, BrainRun, BrainSource
from apps.brain.schemas import BrainJudgmentIn, BrainRunContext
from apps.events.models import Event
from tests.fixtures.brain_findings import LINES, finding_world, start_run as _run, tied_chat as _chat
from tests.fixtures.brain_world import member, user
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
J = "application/json"


@built_once
def w():
    return finding_world()


def _day(n):
    return (timezone.now().date() + dt.timedelta(days=n)).isoformat()


def _j(**kw):
    return {"confidence": 0.8, "basis": "seen in three sessions", "stakes": "low", "route": "act", "question": "", "link": "",
            "prediction": {"claim": "no session hits the ECS refusal again", "check_by": _day(14)}, **kw}


def _emit(run, src, key="deploy:ecs-role", **kw):
    return emit.emit(run, kind="finding", title=f"deploys fail on the ECS role ({key})", source_ids=[src], key=key,
                     body={"type": "provision", "evidence": [{"source": src, "index": 1, "quote": "permission denied"}]},
                     judged=_j(**kw))


def _due(out, confidence=None):
    """`out`'s prediction's day has come."""
    p = {**out.judgment["prediction"], "check_by": _day(0)}
    if confidence is not None:
        p["confidence"] = confidence
    BrainOutput.objects.filter(pk=out.pk).update(judgment={**out.judgment, "prediction": p})


def _later(w, run, who="bob"):
    BrainRun.objects.filter(pk=run.pk).update(state=BrainRun.DONE)
    _chat(w["ws"], w[who], "later", LINES)
    nxt, why = targets.start(w["target"])
    assert nxt is not None, why
    return nxt


@pytest.mark.parametrize("bad", [{"confidence": 1.2}, {"stakes": "high", "route": "act"}, {"route": "owner"},
                                 {"link": "javascript:alert(1)"}, {"route": "soon"}, {"basis": ""},
                                 {"stricter": "it is refused"},
                                 {"stakes": "high", "route": "owner", "question": "Shall we?", "stricter": "it is refused"}])
def test_a_judgment_that_says_too_little_or_lets_an_agent_act_on_high_stakes_is_refused(bad):
    BrainJudgmentIn.model_validate(_j())
    with pytest.raises(ValidationError):
        BrainJudgmentIn.model_validate(_j(**bad))


@pytest.mark.parametrize("days", [0, judgment.MAX_CHECK_DAYS + 1])
def test_a_prediction_is_checked_on_a_day_to_come_within_the_limit(w, days):
    run, [src] = _run(w)
    with pytest.raises(emit.EmitRefusedError, match="check_by"):
        _emit(run, src, prediction={"claim": "it will not happen again", "check_by": _day(days)})
    assert not BrainOutput.objects.exists()


def test_a_judgment_is_scrubbed_like_the_body(w):
    run, [src] = _run(w)
    token = "ghp_" + "a1B2" * 9
    out = _emit(run, src, basis=f"the log shows {token}")
    assert token not in json.dumps(out.judgment)


def test_a_repeat_takes_the_newer_judgment_but_a_waiting_prediction_stays(w):
    run, [src] = _run(w)
    first = _emit(run, src, link="https://github.com/x/y/pull/1")
    nxt = _later(w, run)
    src2 = reading.read_next(nxt, limit=5)["sources"][0]["source"]
    again = _emit(nxt, src2, confidence=0.95, prediction={"claim": "something else entirely", "check_by": _day(30)})
    assert again.pk == first.pk and again.folded
    assert again.judgment["confidence"] == 0.95 and again.judgment["link"].endswith("/pull/1")
    assert again.judgment["prediction"] == first.judgment["prediction"]          # made at 0.8, still to be checked


def test_a_run_adds_the_link_of_its_own_fix_without_counting_a_sighting(w):
    run, [src] = _run(w)
    first = _emit(run, src)
    assert _emit(run, src, link="https://github.com/x/y/pull/2").pk == first.pk
    first.refresh_from_db()
    assert first.judgment["link"].endswith("/pull/2") and first.seen == 1
    nxt = _later(w, run)
    src2 = reading.read_next(nxt, limit=5)["sources"][0]["source"]
    assert _emit(nxt, src2).seen == 2
    again = _emit(nxt, src2, link="https://github.com/x/y/pull/3")
    assert again.seen == 2 and len(again.sightings) == 2 and again.judgment["link"].endswith("/pull/3")


def test_a_short_repeat_that_adds_a_link_leaves_the_finding_s_words(w):
    run, [src] = _run(w)
    first = _emit(run, src)

    def short(url, text):
        return emit.emit(run, kind="finding", title="with its link", source_ids=[src], key="deploy:ecs-role",
                         body={"what_happened": text}, judged=_j(link=url))

    linked = short("https://github.com/x/y/pull/2", "fixed in the PR")
    assert linked.pk == first.pk and linked.judgment["link"].endswith("/pull/2")
    assert (linked.title, linked.body, linked.seen) == (first.title, first.body, 1)
    # the link it already has is no news, so what differs is the words: they are taken, still as one sighting
    assert short("https://github.com/x/y/pull/2", "said better").body["what_happened"] == "said better"
    assert BrainOutput.objects.get(pk=first.pk).seen == 1


def _shipped_in(src, *actions, number=7):
    """The session behind `src` did this to pull request x/y#`number`."""
    session = BrainSource.objects.get(pk=src).session
    session.activity = {"prs": [{"repo": "x/y", "number": number, "url": "", "actions": list(actions)}]}
    session.save(update_fields=["activity"])


def test_what_the_session_it_was_read_in_already_fixed_is_no_new_finding(w):
    run, [src] = _run(w)
    _shipped_in(src, "created", "merge")
    with pytest.raises(emit.EmitRefusedError, match="already fixed"):
        _emit(run, src, link="https://github.com/X/y/pull/7/files")
    assert not BrainOutput.objects.exists()
    assert _emit(run, src).pk                                                     # what is left over, on its own


@pytest.mark.parametrize(("actions", "number"), [(("created",), 7), (("merge",), 7), (("created", "merge"), 8)])
def test_a_finding_is_kept_when_its_link_is_not_a_fix_that_session_shipped(w, actions, number):
    """A pull request still open, one of someone else's, and another one than the finding's."""
    run, [src] = _run(w)
    _shipped_in(src, *actions, number=number)
    assert _emit(run, src, link="https://github.com/x/y/pull/7").pk


def test_a_fix_shipped_in_a_session_still_reaches_the_finding_it_repeats_or_that_came_back(w):
    run, [src] = _run(w)
    first = _emit(run, src)
    nxt = _later(w, run)
    src2 = reading.read_next(nxt, limit=5)["sources"][0]["source"]
    _shipped_in(src2, "created", "merge")
    link = "https://github.com/x/y/pull/7"
    again = _emit(nxt, src2, link=link)
    assert again.pk == first.pk and again.judgment["link"] == link
    findings.set_status(BrainOutput.objects.get(pk=first.pk), "done", by=w["owner"])
    BrainSource.objects.get(pk=src2).session.messages.update(created_at=timezone.now())       # said since it was done
    back = _emit(nxt, src2, link=link, confidence=0.7)
    assert back.pk != first.pk and back.recurs_of_id == first.pk


def test_a_later_run_is_told_what_is_due_marks_it_once_and_the_scorecard_counts_it(w):
    run, [src] = _run(w)
    a, b, gone = _emit(run, src, key="a"), _emit(run, src, key="b"), _emit(run, src, key="c")
    assert context.document(run)["predictions_due"] == []                         # none has come due
    _due(a, 0.95)
    _due(b)
    _due(gone)
    findings.set_status(BrainOutput.objects.get(pk=a.pk), "done", by=w["owner"])   # a done finding's still counts
    findings.set_status(BrainOutput.objects.get(pk=gone.pk), "dismissed", by=w["owner"])
    nxt = _later(w, run)
    doc = context.document(nxt)
    assert [p["id"] for p in doc["predictions_due"]] == [a.pk, b.pk]
    BrainRunContext.model_validate(doc)
    assert any("brain_mark_prediction" in line and "Predictions" in line for line in context.prompt_lines(nxt))
    judgment.mark(nxt, a.pk, held=False, why="two sessions hit it again", because="weak_fix")
    judgment.mark(nxt, b.pk, held=True, why="no session hit it", because="not_met")
    with pytest.raises(judgment.JudgmentError):
        judgment.mark(nxt, a.pk, held=True, why="changed my mind", because="not_met")
    a.refresh_from_db()
    assert a.judgment["prediction"] is None and a.judgment["scored"][0]["held"] is False
    assert context.document(nxt)["predictions_due"] == []
    card = scorecard.scorecard(w["owner"], w["ws"].slug, [w["ws"].slug], as_person=True)
    bands = {x["low"]: (x["held"], x["missed"], x["pending"]) for x in card["targets"][0]["bands"]}
    assert bands == {0.0: (0, 0, 0), 0.5: (0, 0, 0), 0.7: (1, 0, 1), 0.9: (0, 1, 0)}


def test_a_run_marks_only_its_own_learners_findings(w):
    run, [src] = _run(w)
    out = _emit(run, src)
    BrainOutput.objects.filter(pk=out.pk).update(subject="other")
    with pytest.raises(judgment.JudgmentError):
        judgment.mark(run, out.pk, held=True, why="not this run's to mark", because="not_met")


def _post(u, out, body):
    c = Client()
    c.force_login(u)
    return c.post(f"/api/w/{out.workspace_id}/brain/outputs/{out.pk}/restate", data=json.dumps(body), content_type=J)


def test_restating_keeps_the_evidence_and_what_was_marked_and_is_logged(w):
    run, [src] = _run(w)
    out = _emit(run, src)
    BrainOutput.objects.filter(pk=out.pk).update(body={**out.body, "proof": "old"},
                                                 judgment={**out.judgment, "scored": [{"held": True, "confidence": 0.8}]})
    r = _post(w["owner"], out, {"judgment": _j(stakes="high", route="owner", question="Close it? Yes."),
                                "title": "Say it plainly", "body": {"proof": None, "suggested_fix": "one line"}})
    assert r.status_code == 200, r.content
    got = r.json()
    assert got["title"] == "Say it plainly" and "proof" not in got["body"] and got["body"]["suggested_fix"] == "one line"
    assert got["body"]["evidence"] == out.body["evidence"] and got["judgment"]["scored"] and got["status"] == "open"
    logged = Event.objects.get(kind="output.restated")
    assert logged.payload["judgment_to"]["route"] == "owner" and "plainly" not in json.dumps(logged.payload)
    assert _post(w["owner"], out, {"judgment": _j(), "body": {"evidence": []}}).status_code == 422
    findings.set_status(BrainOutput.objects.get(pk=out.pk), "done", by=w["owner"])
    assert _post(w["owner"], out, {"judgment": _j()}).status_code == 422


def test_a_restatement_with_no_new_claim_leaves_the_waiting_one_as_it_was_made(w):
    """Reviewing a finding's confidence must not rewrite what learning said when it made the claim, even once due."""
    run, [src] = _run(w)
    out = _emit(run, src)
    _due(out)
    out.refresh_from_db()
    made = out.judgment["prediction"]
    judged = {k: v for k, v in _j(confidence=0.3, basis="checked on main: mostly fixed").items() if k != "prediction"}
    r = _post(w["owner"], out, {"judgment": judged})
    assert r.status_code == 200, r.content
    got = r.json()["judgment"]
    assert got["confidence"] == 0.3 and got["prediction"] == made and made["confidence"] == 0.8
    BrainOutput.objects.filter(pk=out.pk).update(judgment={})                  # one that never had a claim gets none
    assert _post(w["owner"], out, {"judgment": judged}).json()["judgment"]["prediction"] is None


def test_only_the_people_who_act_for_its_audience_restate_a_finding(w):
    run, [src] = _run(w)
    out = _emit(run, src)
    plain, stranger = user("plain"), user("stranger")
    member(plain, w["ws"])
    assert _post(plain, out, {"judgment": _j()}).status_code in (403, 404)
    assert _post(stranger, out, {"judgment": _j()}).status_code in (403, 404)


def test_a_status_set_from_an_old_copy_never_puts_back_words_a_removal_took_out(w):
    from apps.brain import cascade

    run, [src] = _run(w)
    old = _emit(run, src)
    cascade.withdraw(BrainOutput.objects.filter(pk=old.pk))
    with pytest.raises(ValueError, match="withdrawn"):
        findings.set_status(old, "done", by=w["owner"], signal="mcp_tool_errors:brain_read")
    old.refresh_from_db()
    assert (old.body, old.title, old.judgment, old.status) == ({}, "", {}, "open")


def test_references_added_from_two_old_copies_are_both_kept(w):
    run, [src] = _run(w)
    out = _emit(run, src)
    findings.set_status(out, "done", by=w["owner"])
    one, two = BrainOutput.objects.get(pk=out.pk), BrainOutput.objects.get(pk=out.pk)
    findings.add_refs(one, [{"kind": "pr", "url": "https://github.com/a/b/pull/1"}], by=w["owner"])
    findings.add_refs(two, [{"kind": "pr", "url": "https://github.com/a/b/pull/2"}], by=w["owner"])
    out.refresh_from_db()
    assert [r["url"][-1] for r in out.fix_refs] == ["1", "2"]


def test_a_finding_already_over_the_size_limit_can_still_be_said_again(w):
    run, [src] = _run(w)
    out = _emit(run, src)
    BrainOutput.objects.filter(pk=out.pk).update(body={**out.body, "examples": ["x" * emit.MAX_BODY_CHARS]})
    assert judgment.restate(out, _j(), title="Say it plainly").title == "Say it plainly"
    with pytest.raises(judgment.JudgmentError, match="within"):
        judgment.restate(out, _j(), body={"suggested_fix": "longer still"})


def test_restated_facts_meet_the_rule_an_emit_meets(w):
    run, [src] = _run(w)
    out = _emit(run, src)
    with pytest.raises(judgment.JudgmentError, match="no agent"):
        judgment.restate(out, _j(), body={"facts": [{"predicate": "affects", "object": "agent:nobody"}]})


def test_a_later_check_that_a_fix_did_not_hold_opens_the_finding_again(w):
    run, [src] = _run(w)
    old, fresh, held = (_emit(run, src, key=k) for k in "abc")
    pr = [{"kind": "pr", "url": "https://github.com/acme/relay/pull/9"}]
    for o in (old, fresh, held):
        _due(o)
        findings.set_status(BrainOutput.objects.get(pk=o.pk), "done", by=w["owner"], refs=pr)
    BrainOutput.objects.filter(pk__in=(old.pk, held.pk)).update(status_at=timezone.now() - dt.timedelta(days=5),
                                                                last_seen_at=timezone.now() - dt.timedelta(days=60))
    nxt = _later(w, run)
    judgment.mark(nxt, old.pk, held=False, why="two sessions hit it again", because="weak_fix")
    judgment.mark(nxt, fresh.pk, held=False, why="seen just before the fix", because="weak_fix")
    judgment.mark(nxt, held.pk, held=True, why="no session hit it", because="not_met")
    for o in (old, fresh, held):
        o.refresh_from_db()
    assert (old.status, fresh.status, held.status) == ("open", "done", "done")
    assert "two sessions hit it again" in old.status_why and old.fix_refs == pr       # what was tried stays on it
    assert not findings.faded(old, findings.fade_days_of(old))      # the check just saw it: it is there to be worked


def test_what_a_check_saw_from_before_the_fix_is_not_counted_against_it(w):
    from apps.brain.models import BrainRunRead  # noqa: PLC0415 — only this test marks by source

    run, [src] = _run(w)
    a, b = _emit(run, src, key="a"), _emit(run, src, key="b")
    for o in (a, b):
        _due(o)
        findings.set_status(BrainOutput.objects.get(pk=o.pk), "done", by=w["owner"])
    BrainOutput.objects.filter(pk__in=(a.pk, b.pk)).update(status_at=timezone.now() - dt.timedelta(days=5))
    nxt = _later(w, run)
    old, new = src, reading.read_next(nxt, limit=5)["sources"][0]["source"]
    BrainRunRead.objects.get_or_create(run=nxt, source_id=old)
    began = BrainSource.objects.get(pk=old).session
    type(began).objects.filter(pk=began.pk).update(created_at=timezone.now() - dt.timedelta(days=9))

    def mark(o, sources, because="before_fix"):
        return judgment.mark(nxt, o.pk, held=False, why="it was seen again", because=because, sources=sources)

    for named in ([], [new], [old, new]):                                  # its word is not enough: canopy dates them
        with pytest.raises(judgment.JudgmentError, match="before_fix"):
            mark(a, named)
    with pytest.raises(judgment.JudgmentError, match="did not read"):
        mark(a, [999_999])
    mark(a, [old], because="weak_fix")
    mark(b, [old, new], because="less_often")
    a.refresh_from_db()
    b.refresh_from_db()
    assert a.status == "done" and not a.judgment.get("scored")
    assert a.judgment["prediction"]["check_by"] == _day(judgment.AGAIN_DAYS)
    assert b.status == "open" and b.judgment["scored"][0]["because"] == "less_often"


def test_a_run_links_the_fix_of_a_finding_it_saw_last_by_id_alone(w):
    """With neither its words nor its sources: a long run's client compacts them away."""
    run, [src] = _run(w)
    first = _emit(run, src)
    out = findings.add_link(run, first.pk, "https://github.com/x/y/pull/2")
    out.refresh_from_db()
    assert out.judgment == {**first.judgment, "link": "https://github.com/x/y/pull/2"}
    assert (out.title, out.body, out.seen, out.sightings) == (first.title, first.body, 1, first.sightings)
    nxt = _later(w, run)
    assert findings.add_link(nxt, first.pk, "https://github.com/x/y/pull/3") is None     # not seen by this run yet
    src2 = reading.read_next(nxt, limit=5)["sources"][0]["source"]
    _emit(nxt, src2)                                                                      # folds into it
    assert findings.add_link(nxt, first.pk, "https://github.com/x/y/pull/3").seen == 2
    assert findings.add_link(run, first.pk, "https://github.com/x/y/pull/4") is None      # another run saw it since
    BrainOutput.objects.filter(pk=first.pk).update(state=BrainOutput.WITHDRAWN)
    assert findings.add_link(nxt, first.pk, "https://github.com/x/y/pull/5") is None


@pytest.mark.parametrize(("held", "because"), [(False, "seen_working"), (True, "weak_fix"), (False, "")])
def test_a_mark_says_why_in_words_that_fit_it_or_nothing_is_marked(w, held, because):
    run, [src] = _run(w)
    a = _emit(run, src, key="a")
    _due(a)
    nxt = _later(w, run)
    with pytest.raises(judgment.JudgmentError, match="one of"):
        judgment.mark(nxt, a.pk, held=held, why="what showed it", because=because)
    assert [p["id"] for p in context.document(nxt)["predictions_due"]] == [a.pk]
