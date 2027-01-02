"""The quality of what learners write: every quote is grounded in a row the run read, a dismissed finding stays
dismissed through its cooldown, a done one that comes back says so, a finding knows how many sessions and people it
reaches, it fades by the window of its type, and each target has a scorecard of how its findings land."""
from __future__ import annotations

import datetime as dt

import pytest

from django.utils import timezone

from apps.brain import budget, cascade, context, emit, findings, grounding, runs, scorecard, sources
from apps.brain.models import BrainOutput, BrainRunRead, BrainSource, OutputLineage
from apps.canopy_sessions.models import Message, Session
from tests.fixtures.brain_findings import LINES, finding_world, start_run as _run, tied_chat as _chat
from tests.fixtures.accounts import logged_in as _c
from tests.fixtures.brain_world import ago as _ago
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
J = "application/json"


@built_once
def w():
    return finding_world()


def _emit(run, src, evidence, key="deploy:ecs-role", **body):
    return emit.emit(run, kind="finding", title=f"deploys fail on the ECS role ({key})", source_ids=[src], key=key,
                     body={"type": "provision", **body, "evidence": evidence})


# ---- 1. quote grounding --------------------------------------------------------------------------------------------

def test_fold_ignores_case_whitespace_quotes_dashes_and_marks():
    assert grounding.holds('THE DEPLOY failed: "permission denied"', LINES[1])
    assert grounding.holds("i'll retry it - with the **admin** role", LINES[2])
    assert grounding.holds("Please deploy … branch now", LINES[0])
    assert grounding.holds("Please deploy [...] now", LINES[0])
    assert not grounding.holds("branch now ... Please deploy", LINES[0])       # pieces must come in order
    assert not grounding.holds("Please deploy the main branch", LINES[0])


def test_a_verbatim_or_normalised_quote_of_a_row_the_run_read_is_kept(w):
    run, [src] = _run(w)
    out = _emit(run, src, [{"source": src, "index": 1, "quote": "the deploy failed: \"permission denied\" on the ECS role"},
                           {"source": src, "index": 2, "quote": "retry it … admin role"}])
    assert out.folded is False and len(out.body["evidence"]) == 2


def test_a_quote_not_in_its_row_is_refused_naming_the_item_and_why(w):
    run, [src] = _run(w)
    good = {"source": src, "index": 0, "quote": "Please deploy the labs branch"}
    with pytest.raises(emit.EmitRefusedError) as e:
        _emit(run, src, [good, {"source": src, "index": 1, "quote": "the deploy timed out on the ECS role"}])
    assert "evidence[1]" in str(e.value) and f"source {src}" in str(e.value) and "message 1" in str(e.value)
    assert "not in that message" in str(e.value) and "permission denied" in str(e.value)    # what the row says
    with pytest.raises(emit.EmitRefusedError) as e:
        _emit(run, src, [{"source": src, "index": 0, "quote": "with the admin role this time"}])
    assert "it is in message 2" in str(e.value)                                         # where it really is
    assert BrainOutput.objects.count() == 0


def test_evidence_from_a_session_the_run_did_not_read_or_past_where_it_read_is_refused(w):
    run, [src] = _run(w)
    other = _chat(w["ws"], w["bob"], "other", ["Please deploy the labs branch now"])
    with pytest.raises(emit.EmitRefusedError) as e:
        _emit(run, src, [{"source": other.pk, "index": 0, "quote": "Please deploy the labs branch"}])
    assert "did not read" in str(e.value) and "evidence[0]" in str(e.value)
    BrainRunRead.objects.filter(run=run, source_id=src).update(through=1)
    with pytest.raises(emit.EmitRefusedError) as e:
        _emit(run, src, [{"source": src, "index": 2, "quote": "retry it with the admin role"}])
    assert "only through message 1" in str(e.value)
    with pytest.raises(emit.EmitRefusedError):
        _emit(run, src, ["a quote without a source"])
    with pytest.raises(emit.EmitRefusedError) as e:
        _emit(run, src, [{"source": src, "index": 3, "quote": "o"}])
    assert "only through" in str(e.value)


def test_a_missing_index_is_found_and_evidence_sources_are_cited(w):
    run, ids = _run(w, ("alice", "deploy"), ("bob", "again"))
    a, b = ids
    out = emit.emit(run, kind="finding", title="t", source_ids=[a], key="k",
                    body={"evidence": [{"source": b, "quote": "permission denied"}]})
    assert out.body["evidence"][0]["index"] == 1
    cited = set(OutputLineage.objects.filter(output_id=str(out.pk), cited=True).values_list("source_id", flat=True))
    assert cited == {a, b}


def test_a_quote_too_short_to_show_anything_is_refused_unless_it_is_the_whole_row(w):
    run, [src] = _run(w)
    with pytest.raises(emit.EmitRefusedError) as e:
        _emit(run, src, [{"source": src, "index": 0, "quote": "deploy"}])
    assert "too short" in str(e.value)
    assert _emit(run, src, [{"source": src, "index": 3, "quote": "ok"}]).pk


# ---- 2. dismissals are remembered; a done one that comes back says so ---------------------------------------------

def _ev(src, i=1):
    return [{"source": src, "index": i, "quote": LINES[i]}]


def _again(w, title="again"):
    run, [src] = _run(w, ("bob", title))
    return run, src


def test_a_repeat_of_a_dismissed_finding_folds_and_stays_dismissed_until_the_cooldown_ends(w):
    run, [src] = _run(w)
    out = _emit(run, src, _ev(src))
    findings.set_status(out, "dismissed", by=w["owner"])
    runs.finish(run, ok=True)
    run, src = _again(w)
    doc = context.document(run)
    assert doc["dismissed_findings_total"] == 1 and doc["dismissed_findings"][0]["key"] == "deploy:ecs-role"
    assert "dismissed — don't re-raise unless something changed" in runs.prompt(w["sys"], run)
    again = _emit(run, src, _ev(src))
    assert again.folded and again.pk == out.pk and again.status == "dismissed" and again.seen == 2
    assert len(again.sightings) == 2
    runs.finish(run, ok=True)
    BrainOutput.objects.filter(pk=out.pk).update(status_at=_ago(days=budget.DISMISS_COOLDOWN_DAYS + 1))
    run, src = _again(w, "later")
    assert context.document(run)["dismissed_findings"] == []
    fresh = _emit(run, src, _ev(src))
    assert fresh.folded is False and fresh.pk != out.pk and fresh.status == "open" and fresh.recurs_of_id is None


def test_the_cooldown_is_the_target_s_to_set(w):
    url = f"/api/w/acme/brain/targets/{w['target'].pk}/budget"
    r = _c(w["owner"]).patch(url, data={"dismiss_cooldown_days": 5}, content_type=J)
    assert r.status_code == 200 and r.json()["budget"]["dismiss_cooldown_days"] == 5
    w["target"].refresh_from_db()
    run, [src] = _run(w)
    out = _emit(run, src, _ev(src))
    findings.set_status(out, "dismissed", by=w["owner"])
    BrainOutput.objects.filter(pk=out.pk).update(status_at=_ago(days=6))
    assert _emit(run, src, _ev(src, 2)).pk != out.pk


def test_the_context_lists_dismissed_keys_newest_first_and_capped(w, monkeypatch):
    monkeypatch.setattr(findings, "MAX_DISMISSED_IN_CONTEXT", 2)
    run, [src] = _run(w)
    made = [_emit(run, src, _ev(src), key=f"k{i}") for i in range(3)]
    for i, o in enumerate(made):
        findings.set_status(o, "dismissed", by=w["owner"])
        BrainOutput.objects.filter(pk=o.pk).update(status_at=_ago(days=10 - i))
    total, rows = findings.dismissed_for(run, workspace=run.scope or None, limit=findings.MAX_DISMISSED_IN_CONTEXT)
    assert total == 3 and [r["key"] for r in rows] == ["k2", "k1"]
    shown = context.document(run)
    assert shown["dismissed_findings_total"] == 3 and len(shown["dismissed_findings"]) == 2


def test_a_repeat_of_a_done_finding_is_a_new_one_that_came_back(w):
    run, [src] = _run(w)
    out = _emit(run, src, _ev(src))
    findings.set_status(out, "done", by=w["owner"])
    runs.finish(run, ok=True)
    run, src = _again(w)
    _written(src, out, days=1)
    back = _emit(run, src, _ev(src))
    assert back.folded is False and back.pk != out.pk and back.recurs_of_id == out.pk
    rows = {o["id"]: o for o in _c(w["owner"]).get("/api/w/acme/brain/outputs/?status=open").json()}
    assert rows[back.pk]["came_back"] is True and rows[back.pk]["recurs_of"] == out.pk


def _written(src, out, *, days):
    """Every message of `src` was written this many days after `out` was done (before, when negative)."""
    out.refresh_from_db()
    Message.objects.filter(session__brain_sources=src).update(created_at=out.status_at + dt.timedelta(days=days))


def test_a_repeat_read_after_the_fix_but_written_before_it_is_a_sighting_of_the_done_one(w):
    run, [src] = _run(w)
    out = _emit(run, src, _ev(src))
    findings.set_status(out, "done", by=w["owner"], worth_knowing="Use the new command.")
    runs.finish(run, ok=True)
    run, src = _again(w)
    _written(src, out, days=-1)
    again = _emit(run, src, _ev(src), title_only="other words")
    again.refresh_from_db()
    assert again.pk == out.pk and again.status == "done" and again.seen == 2 and len(again.sightings) == 2
    assert again.body == out.body and again.body["worth_knowing"] == "Use the new command."
    assert BrainOutput.objects.count() == 1
    assert OutputLineage.objects.filter(output_id=str(out.pk), source_id=src, cited=True).exists()


def test_one_quote_written_since_the_fix_or_none_at_all_is_a_return(w):
    run, [src] = _run(w)
    out = _emit(run, src, _ev(src))
    findings.set_status(out, "done", by=w["owner"])
    runs.finish(run, ok=True)
    run, src = _again(w)
    _written(src, out, days=-1)
    Message.objects.filter(session__brain_sources=src, turn_index=2).update(
        created_at=out.status_at + dt.timedelta(hours=1))
    back = _emit(run, src, _ev(src) + _ev(src, 2))
    assert back.pk != out.pk and back.recurs_of_id == out.pk
    BrainOutput.objects.filter(pk=back.pk).delete()
    bare = emit.emit(run, kind="finding", title="t", source_ids=[src], key=out.key, body={"type": "provision"})
    assert bare.pk != out.pk and bare.recurs_of_id == out.pk


def test_a_run_links_its_fix_to_its_finding_after_it_was_marked_done(w):
    run, [src] = _run(w)
    out = _emit(run, src, _ev(src))
    findings.set_status(out, "done", by=w["owner"])
    link = "https://github.com/x/y/pull/2"
    assert findings.add_link(run, out.pk, link).judgment["link"] == link
    _written(src, out, days=-1)
    again = emit.emit(run, kind="finding", title="again", source_ids=[src], key=out.key, body={"evidence": _ev(src)},
                      judged={"confidence": 0.7, "basis": "seen once", "stakes": "low", "route": "act",
                              "link": "https://github.com/x/y/pull/4",
                              "prediction": {"claim": "it stops happening", "check_by": str(_ago(days=-9).date())}})
    again.refresh_from_db()
    assert again.pk == out.pk and again.seen == 1 and again.judgment == {"link": "https://github.com/x/y/pull/4"}
    runs.finish(run, ok=True)
    assert findings.add_link(_again(w)[0], out.pk, "https://github.com/x/y/pull/3") is None   # not that run's finding


def test_the_page_s_copy_of_a_run_context_names_no_dismissed_finding(w):
    run, [src] = _run(w)
    findings.set_status(_emit(run, src, _ev(src)), "dismissed", by=w["owner"])
    runs.finish(run, ok=True)
    run, _src = _again(w)
    runs.finish(run, ok=True)
    shown = next(r for r in _c(w["owner"]).get("/api/w/acme/brain/state/runs").json()["runs"] if r["id"] == run.pk)
    assert shown["context"]["dismissed_findings"] == [] and shown["context"]["dismissed_findings_total"] == 1


# ---- 3. breadth: sessions and people across every fold ------------------------------------------------------------

def test_a_finding_counts_the_sessions_and_people_it_reaches_across_folds(w):
    run, [src] = _run(w)
    out = _emit(run, src, _ev(src))
    row = next(o for o in _c(w["owner"]).get("/api/w/acme/brain/outputs/").json() if o["id"] == out.pk)
    assert (row["sessions_seen"], row["people_seen"], row["breadth"]) == (1, 1, "single session")
    runs.finish(run, ok=True)
    run, src2 = _again(w)
    _emit(run, src2, _ev(src2))
    row = next(o for o in _c(w["owner"]).get("/api/w/acme/brain/outputs/").json() if o["id"] == out.pk)
    assert (row["sessions_seen"], row["people_seen"], row["breadth"]) == (2, 2, "pattern")
    assert len(row["sightings"]) == 2 and row["sightings"] == sorted(row["sightings"])


def test_a_finding_made_before_sightings_were_kept_shows_when_it_was_made_and_last_seen(w):
    run, [src] = _run(w)
    out = _emit(run, src, _ev(src))
    BrainOutput.objects.filter(pk=out.pk).update(sightings=[], last_seen_at=_ago(days=1))
    out.refresh_from_db()
    assert len(findings.sighting_times(out)) == 2


# ---- 4. fading by the type of a finding ----------------------------------------------------------------------------

def test_a_finding_fades_by_the_window_of_its_type(w):
    run, [src] = _run(w)
    design = _emit(run, src, _ev(src), key="a", type="design")
    friction = _emit(run, src, _ev(src), key="b", type="defect", signal="friction")
    plain = _emit(run, src, _ev(src), key="c", type="something-else")
    BrainOutput.objects.filter(pk__in=[design.pk, friction.pk, plain.pk]).update(last_seen_at=_ago(days=30))
    faded = {o["id"]: o["faded"] for o in _c(w["owner"]).get("/api/w/acme/brain/outputs/").json()}
    assert faded == {design.pk: False, friction.pk: True, plain.pk: True}
    assert {f["id"] for f in context.document(run)["open_findings"]} == {design.pk}
    url = f"/api/w/acme/brain/targets/{w['target'].pk}/budget"
    r = _c(w["owner"]).patch(url, data={"fade_days": 40, "fade_days_by_type": {"design": 10}}, content_type=J)
    assert r.status_code == 200 and r.json()["budget"]["fade_windows"]["design"] == 10
    faded = {o["id"]: o["faded"] for o in _c(w["owner"]).get("/api/w/acme/brain/outputs/").json()}
    assert faded == {design.pk: True, friction.pk: True, plain.pk: False}      # no known type: the target's fade_days


def test_the_defaults_by_type_and_their_checks():
    assert budget.fade_days_for(None, {"type": "provision"}) == 21
    assert budget.fade_days_for(None, {"type": "skill"}) == budget.fade_days_for(None, {"signal": "over_claim"}) == 45
    assert budget.fade_days_for(None, {"type": "design", "signal": "friction"}) == 90       # its type first
    assert budget.fade_days_for(None, {}) == budget.FADE_DAYS and budget.fade_days_for(None, "x") == budget.FADE_DAYS


@pytest.mark.parametrize("bad", [{"design": 0}, {"design": 400}, {"no spaces": 10}, {"design": -3}])
def test_a_target_s_windows_by_type_are_checked(w, bad):
    url = f"/api/w/acme/brain/targets/{w['target'].pk}/budget"
    assert _c(w["owner"]).patch(url, data={"fade_days_by_type": bad}, content_type=J).status_code == 422


# ---- 5. the scorecard ----------------------------------------------------------------------------------------------

def test_the_scorecard_counts_each_target_s_findings_by_week_and_status(w):
    run, [src] = _run(w)
    made = [_emit(run, src, _ev(src), key=f"k{i}") for i in range(5)]
    for o, status in zip(made, ("accepted", "done", "dismissed", "dismissed"), strict=False):
        findings.set_status(o, status, by=w["owner"])
    BrainOutput.objects.filter(pk=made[4].pk).update(last_seen_at=_ago(days=60))         # open but faded
    runs.finish(run, ok=True)
    run, src = _again(w)
    _emit(run, src, _ev(src), key="k1")                                                   # came back after done
    got = _c(w["owner"]).get("/api/w/acme/brain/scorecard")
    assert got.status_code == 200, got.content
    body = got.json()
    assert len(body["weeks"]) == scorecard.WEEKS
    [t] = body["targets"]
    assert t["target"] == w["target"].pk and t["learner"] == "sys" and len(t["weeks"]) == scorecard.WEEKS
    assert (t["accepted"], t["fixed"], t["done"], t["dismissed"], t["open"]) == (1, 1, 0, 2, 2)     # shipped, not stopped
    assert t["precision"] == 0.5 and t["came_back"] == 1
    assert (t["open_now"], t["faded_now"]) == (2, 1)
    assert t["by_people"] == 4
    assert sum(wk["dismissed"] for wk in t["weeks"]) == 2 and t["weeks"][-1]["open"] == 2


def test_the_scorecard_counts_only_findings_the_viewer_may_read(w):
    run, [src] = _run(w)
    _emit(run, src, _ev(src))
    body = _c(w["alice"]).get("/api/w/acme/brain/scorecard").json()              # a member: system findings are not hers
    assert all(t["open"] == 0 and t["open_now"] == 0 and t["precision"] is None for t in body["targets"])


def test_week_starts_are_mondays_oldest_first():
    starts = scorecard.week_starts(dt.datetime(2026, 11, 19, 12, tzinfo=dt.UTC))
    assert starts[-1] == dt.date(2026, 11, 16) and starts[0] == dt.date(2026, 9, 28)
    assert all(d.weekday() == 0 for d in starts)


def test_a_finding_whose_source_was_a_session_without_rows_cannot_ground(w):
    s = Session.objects.create(workspace=w["ws"], created_by=w["alice"], origin=Session.ORIGIN_WEB, title="empty")
    src = sources.for_session(s)
    run, _ids = _run(w)
    BrainRunRead.objects.create(run=run, source=BrainSource.objects.get(pk=src.pk), through=-1)
    with pytest.raises(emit.EmitRefusedError) as e:
        _emit(run, src.pk, [{"source": src.pk, "index": 0, "quote": "anything at all"}])
    assert "served no message of source" in str(e.value)


def test_a_finding_without_its_target_takes_the_workspace_s_window_never_an_agent_s(w):
    from apps.agents.models import Agent
    from apps.brain import targets
    from apps.brain.models import BrainTarget
    from tests.fixtures.brain_world import aim

    targets.remove(w["target"])
    about = Agent.objects.create(slug="narrow", name="Narrow", owner=w["owner"], workspace=w["ws"])
    narrow = aim(w["sys"], w["ws"], by=w["owner"], agent=about)              # the older of the two
    BrainTarget.objects.filter(pk=narrow.pk).update(fade_days=3)
    whole = aim(w["sys"], w["ws"], by=w["owner"])
    BrainTarget.objects.filter(pk=whole.pk).update(fade_days=77)
    assert findings.fade_days_of(BrainOutput(capability=w["sys"], workspace=w["ws"], body={})) == 77


def test_the_reason_a_person_gives_reaches_the_learners_next_run(w):
    run, _ = _run(w)
    out = BrainOutput.objects.create(capability=w["sys"], workspace=w["ws"], kind="finding", subject_type="system",
                                     subject=run.subject, title="Slow page", key="page:slow")

    def put(**body):
        r = _c(w["owner"]).post(f"/api/w/acme/brain/outputs/{out.pk}/status", body, content_type=J)
        assert r.status_code == 200, r.content
        return r.json()

    assert put(status="open", why="Real, but only on Mondays.")["status_why"] == "Real, but only on Mondays."   # nothing decided
    assert context.document(run)["open_findings"][0]["why"] == "Real, but only on Mondays."
    assert put(status="dismissed", why='Under a second is fine.\nDon\'t "raise" these.')["status"] == "dismissed"
    [gone] = context.document(run)["dismissed_findings"]
    assert gone["why"] == 'Under a second is fine. Don\'t "raise" these.'
    assert 'People said: "Under a second is fine. Don\'t \\"raise\\" these."' in "\n".join(context._dismissed_lines(
        context.document(run)))
    assert put(status="open")["status_why"] == ""                             # undone: the reason goes with it
    long = put(status="dismissed", why="x" * 900)["status_why"]
    assert len(long) == 900 and "cut; whole in `brain_run`" in context._dismissed_lines(context.document(run))[1]
    assert context.document(run)["dismissed_findings"][0]["why"] == long       # and it is: a run cannot open `get_output`


def test_the_reason_that_stood_stays_on_a_finding_set_done(w):
    """An agent marked an accepted finding done and gave no reason: the note of the owner's yes was gone."""
    run, _ = _run(w)
    out = BrainOutput.objects.create(capability=w["sys"], workspace=w["ws"], kind="finding", subject_type="system",
                                     subject=run.subject, title="Slow page", key="page:slow", body={"reason_before": "A run's."})
    findings.set_status(out, "accepted", by=w["owner"], why="Yes, on the big boards only.")
    proof = {"how": "prevents", "checked": "Opened it."}
    out = findings.set_status(out, "done", by=w["owner"], proof=proof)
    out = findings.set_status(out, "done", by=w["owner"], proof={**proof, "checked": "Opened it twice."})
    got = _c(w["owner"]).get(f"/api/brain/outputs/{out.pk}").json()
    assert got["status_why"] == ""                                           # what was left to do is no reason it is done
    assert got["reason_before"] == "Yes, on the big boards only."             # and no run can write it
    assert got["fix_proof"] == {"how": "prevents", "checked": "Opened it twice."}

    out = findings.set_status(out, "open", by=w["owner"])
    out = findings.set_status(out, "done", by=w["owner"])
    assert out.fix_proof == {}                                               # an earlier decision's is not this one's
    findings.set_status(out, "open", by=w["owner"], why="It is slow again.")
    out = findings.set_status(out, "done", by=w["owner"], why="Faster now.")
    assert (out.status_why, out.fix_proof["reason_before"]) == ("Faster now.", "It is slow again.")
    cascade.withdraw(BrainOutput.objects.filter(pk=out.pk))
    out.refresh_from_db()
    assert out.fix_proof == {}


def test_why_a_fix_did_not_hold_outlives_later_notes_and_the_next_fix(w):
    from apps.brain import findings, lately  # noqa: PLC0415

    out = BrainOutput.objects.create(capability=w["sys"], kind="finding", workspace=w["ws"], subject_type="system",
                                     subject="acme", title="Slow page", status="done", status_at=timezone.now() - dt.timedelta(days=2))
    by = w["owner"]
    out = findings.set_status(out, "accepted", by=by, why="The plain case still failed on Tuesday.")
    out = findings.set_status(out, "accepted", by=by, why="Built; waits for Monday's count.")     # a later note
    assert (out.status_why, findings.reopened_why(out)) == ("Built; waits for Monday's count.", "The plain case still failed on Tuesday.")
    out = findings.set_status(out, "done", by=by, proof={"how": "prevents", "checked": "Tried the plain case."})
    assert out.fix_proof["how"] == "prevents" and out.fix_proof["reason_before"] == "Built; waits for Monday's count."
    out = findings.set_status(out, "done", by=by, proof={"how": "catches", "checked": "Tried it once more."})
    since = timezone.now() - dt.timedelta(hours=1)
    got = lately.fixing(BrainOutput.objects.all(), ["acme"], since)
    assert [x["why"] for x in got["reopened_named"]] == ["The plain case still failed on Tuesday."]
    out = findings.set_status(out, "open", by=by)                                       # an Undo says nothing
    assert findings.reopened_why(out) == "The plain case still failed on Tuesday."
    out = findings.set_status(findings.set_status(out, "done", by=by), "open", by=by, why="Now the other case fails.")
    assert findings.reopened_why(out) == "Now the other case fails."


def test_a_reason_given_a_moment_after_a_finding_was_set_back_is_kept_as_the_reason(w):
    from apps.brain import fixes, lately  # noqa: PLC0415

    def told():
        [row] = lately.fixing(BrainOutput.objects.all(), ["acme"], timezone.now() - dt.timedelta(hours=1))["reopened_named"]
        return row["why"]

    out = BrainOutput.objects.create(capability=w["sys"], kind="finding", workspace=w["ws"], subject_type="system", subject="acme",
                                     title="Slow page", status="done", status_at=timezone.now() - dt.timedelta(days=2), judgment={
                                         "scored": [{"held": False, "why": "The check saw it.", "at": timezone.now().isoformat()}]})
    by, agent = w["owner"], {"agent": "ada"}
    out = findings.set_status(out, "open", by=by, why="First fix: the plain case failed.")
    out = findings.set_status(findings.set_status(out, "done", by=by), "open", by=by)            # set back again, no reason yet
    assert told() == "" and findings.reopened_why(out) == "First fix: the plain case failed."    # no older word is its reason
    out = findings.set_status(out, "open", by=w["op"].user, acting=agent, why="Built; waits for Monday.")
    assert findings.reopened_why(out) == "First fix: the plain case failed."                     # an agent's note is no reason
    out = findings.set_status(out, "open", by=by, why="Second fix: the long case failed.")
    out = findings.set_status(out, "accepted", by=w["op"].user, acting=agent, why="Built again.")
    assert told() == findings.reopened_why(out) == "Second fix: the long case failed."           # not what the older check saw
    assert "did not hold: Second fix: the long case failed." in fixes.brief(out, by, w["op"], fixes.FIX)
    out = findings.set_status(out, "accepted", by=by, why="Go on.")                              # only the first words after it
    assert findings.reopened_why(out) == "Second fix: the long case failed."
