"""Random audits and "is Brain getting better": the draw is uniform, once a week, now and before mixed; the labeller, the
learner's operator agent in its own turn, is told neither the week nor what learning found until its label is in; and each
part is a share now against before, with a verdict that says when there is too little to say."""
from __future__ import annotations

import datetime as dt

import pytest
from django.test import Client

from apps.agents.models import Agent
from apps.brain import audits, findings, progress, sources, targets
from apps.brain.api_admin import _audit_out
from apps.brain.models import BrainAudit, BrainOutput, BrainRun, BrainRunRead, OutputLineage
from apps.canopy_sessions.models import Message, Session
from apps.events import activity
from apps.events.models import Activity
from apps.harness import turn_agent_tokens
from apps.harness.models import Runner, RunnerAssignment, Turn
from apps.pulse import measures, weeks
from apps.pulse.counts import count
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.brain_world import agree, brain_world, member, user
from tests.fixtures.built_once import built_once
from tests.fixtures.turns import asked_turn
from tests.token_helpers import bearer_headers

pytestmark = pytest.mark.django_db
NOW = dt.datetime(2026, 12, 23, 12, tzinfo=dt.UTC)          # a Wednesday: the round asks about the week of 14 December
WEEK = dt.date(2026, 12, 14)
IN_WEEK, IN_BEFORE = dt.datetime(2026, 12, 16, 9, tzinfo=dt.UTC), dt.datetime(2026, 12, 2, 9, tzinfo=dt.UTC)
J = "application/json"


@built_once
def w():
    out = brain_world()
    login = user("ada-login")
    member(login, out["ws"], WorkspaceMembership.ADMIN)
    out["ada"] = Agent.objects.create(slug="ada", name="Ada", workspace=out["ws"], owner=out["owner"], user=login)
    out["sys"].operators.set([out["ada"]])
    out["sys"].registered_by = out["owner"]
    out["sys"].save()
    out["target"] = targets.add(out["sys"], workspace=out["ws"], by=out["owner"], operator="ada")
    out["box"] = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, owner=out["owner"], workspace=out["ws"],
                                       last_heartbeat_at=NOW, status=Runner.ONLINE)
    RunnerAssignment.objects.create(agent=out["ada"], runner=out["box"], rank=0)
    out["run"] = BrainRun.objects.create(capability=out["sys"], subject_type="system", subject="acme", purpose="learn",
                                         scope="acme", target=out["target"], state=BrainRun.DONE, finished_at=NOW)
    for who in ("alice", "bob"):
        agree(out[who], "system")
    return out


def _finding(w, i, at=IN_WEEK, confidence=0.93):
    o = BrainOutput.objects.create(capability=w["sys"], kind=findings.FINDING, workspace=w["ws"], run=w["run"],
                                   subject_type="system", subject="acme", title=f"finding {i}",
                                   body={"type": "friction", "what_happened": f"it broke {i}", "suggested_fix": "mend it",
                                         "evidence": [{"source": 1, "index": 2, "quote": "it broke"}]},
                                   judgment={"confidence": confidence, "stakes": "low", "route": "act"})
    BrainOutput.objects.filter(pk=o.pk).update(created_at=at)
    return o


def _session(w, at=IN_WEEK, rows=audits.MIN_ROWS, typed=True, **kw):
    s = Session.objects.create(workspace=w["ws"], created_by=w["alice"], agent=w["ada"], origin=Session.ORIGIN_WEB, **kw)
    Session.objects.filter(pk=s.pk).update(created_at=at)
    if rows:
        Message.objects.create(session=s, role=Message.USER, turn_index=rows - 1, plaintext="do it", typed=typed)
    return type(sources.for_session(s)).objects.get(session=s)


def _read(w, src, at=IN_WEEK):
    r = BrainRunRead.objects.create(run=w["run"], source=src)
    BrainRunRead.objects.filter(pk=r.pk).update(read_at=at)


def _cites(src, o, at=IN_WEEK):
    line = OutputLineage.objects.create(output_kind="brain.output", output_id=str(o.pk), source=src, cited=True,
                                 participant_scope=[])
    OutputLineage.objects.filter(pk=line.pk).update(created_at=at)


def _readable(monkeypatch, ok=lambda sid: True):
    """The labeller may read these sessions; who may read what is `canopy_sessions.access`'s own tests' to hold."""
    monkeypatch.setattr(audits.access, "readable_ids", lambda user, ids: {i for i in ids if ok(i)})


def _audit(w, kind="session", **kw):
    if kind == "session":
        kw.setdefault("source", _session(w))
    a = BrainAudit.objects.create(capability=w["sys"], workspace=w["ws"], kind=kind, labeller=w["ada"].user, week=WEEK,
                                  frame=1, drawn=1, **kw)
    return a


def test_a_round_draws_the_week_and_the_weeks_before_it_once_and_mixes_them(w, monkeypatch):
    _readable(monkeypatch)
    monkeypatch.setattr(audits, "FINDINGS", 5)
    new, old, late = _session(w), _session(w, IN_BEFORE), _session(w, NOW)
    for i in range(12):
        _cites(late, _finding(w, i, IN_WEEK if i % 2 else IN_BEFORE))
    assert audits.draw(NOW) == 12
    rows = list(BrainAudit.objects.order_by("pk"))
    assert {(a.week, a.labeller_id) for a in rows} == {(WEEK, w["ada"].user_id)}
    found = [a for a in rows if a.kind == "finding"]
    assert sorted((a.before, a.frame, a.drawn) for a in found) == [(False, 6, 5)] * 5 + [(True, 6, 5)] * 5
    assert {a.source_id: a.before for a in rows if a.kind == "session"} == {new.pk: False, old.pk: True}
    assert late.pk not in {a.source_id for a in rows}
    assert [a.before for a in rows] != sorted(a.before for a in rows)        # the order does not tell the week
    assert audits.draw(NOW) == 0                                             # once a week
    drawn = {(a.output_id, a.source_id) for a in rows}
    BrainAudit.objects.all().delete()
    audits.draw(NOW)
    assert {(a.output_id, a.source_id) for a in BrainAudit.objects.all()} == drawn      # the same seed, the same draw
    audits.draw(NOW + dt.timedelta(weeks=1))
    later = BrainAudit.objects.filter(week=WEEK + dt.timedelta(weeks=1))
    assert later.exists() and not {(a.output_id, a.source_id) for a in later} & drawn   # nothing is judged twice


def test_a_finding_is_drawn_only_when_the_labeller_may_open_a_session_behind_it(w, monkeypatch):
    shut, open_ = _session(w, rows=0), _session(w, rows=0)
    _readable(monkeypatch, lambda sid: sid != shut.session_id)
    one, both, _nothing = (_finding(w, i) for i in range(3))
    _cites(shut, one)
    _cites(shut, both)
    _cites(open_, both)
    audits.draw(NOW)
    assert list(BrainAudit.objects.filter(kind="finding").values_list("output_id", "frame")) == [(both.pk, 1)]


def test_as_many_sessions_with_a_person_as_without_whatever_ran_most_and_never_a_near_empty_one(w, monkeypatch):
    _readable(monkeypatch)
    monkeypatch.setattr(audits, "SESSIONS", 4)
    people, alone = {_session(w).pk for _ in range(3)}, {_session(w, typed=False).pk for _ in range(9)}
    _session(w, rows=audits.MIN_ROWS - 1)
    audits.draw(NOW)
    got = {a.source_id: a.frame for a in BrainAudit.objects.filter(kind="session")}
    assert len(got.keys() & people) == len(got.keys() & alone) == 2 and len(got) == 4
    assert {got[pk] for pk in got.keys() & people} == {3} and {got[pk] for pk in got.keys() & alone} == {9}


def test_a_week_is_asked_about_two_days_after_it_ended():
    assert audits.round_week(dt.datetime(2026, 12, 22, 23, tzinfo=dt.UTC)) == dt.date(2026, 12, 7)
    assert audits.round_week(dt.datetime(2026, 12, 23, 0, tzinfo=dt.UTC)) == WEEK


def test_only_sessions_open_to_learning_that_the_labeller_may_read_are_drawn(w, monkeypatch):
    mine, not_mine = _session(w), _session(w)
    carols = Session.objects.create(workspace=w["ws"], created_by=w["carol"], origin=Session.ORIGIN_WEB)   # never agreed
    Session.objects.filter(pk=carols.pk).update(created_at=IN_WEEK)
    Message.objects.create(session=carols, role=Message.USER, turn_index=20, plaintext="mine", typed=True)
    sources.for_session(carols)
    _readable(monkeypatch, lambda sid: sid != not_mine.session_id)
    audits.draw(NOW)
    assert list(BrainAudit.objects.filter(kind="session").values_list("source_id", flat=True)) == [mine.pk]


def test_the_labeller_sees_what_learning_found_only_after_its_own_answer(w, monkeypatch):
    _readable(monkeypatch)
    src, f = _session(w, title="A telling title"), _finding(w, 1)
    _read(w, src)
    _cites(src, f)
    audits.draw(NOW)
    turn = asked_turn(w["owner"], agent=w["ada"], prompt="measure", status=Turn.RUNNING, claimed_by=w["box"])
    ada, c = bearer_headers(turn_agent_tokens.issue(turn, w["box"])["token"]), Client()

    def post(path, body):
        return c.post(f"/api/w/acme/brain/audits/{path}", body, content_type=J, **ada)

    got = c.get("/api/w/acme/brain/audits", **ada).json()["pending"]
    text = str(got)
    assert "0.93" not in text and "confidence" not in text and "2026-12" not in text and "telling" not in text
    session, finding = (next(p for p in got if p["kind"] == k) for k in ("session", "finding"))
    assert session["session_ids"] == finding["session_ids"] == [str(src.session_id)]
    assert "finding 1" not in str(session)
    assert post(f"{session['id']}/match", {"caught": 1}).status_code == 422           # not before it is labelled
    r = post(f"{session['id']}/label", {"verdict": "issues", "issues": 3, "issue_types": ["friction", "wrong_fact"]})
    assert r.status_code == 200, r.content
    assert r.json()["match"] is True and [x["title"] for x in r.json()["found"]] == ["finding 1"]
    assert post(f"{session['id']}/label", {"verdict": "none"}).status_code == 422      # once
    assert post(f"{session['id']}/match", {"caught": 4}).status_code == 422            # more than it named
    assert post(f"{session['id']}/match", {"caught": 1}).status_code == 200
    assert post(f"{session['id']}/match", {"caught": 2}).status_code == 422            # once
    assert post(f"{finding['id']}/label", {"verdict": "right"}).status_code == 422     # a real one says cause and fix
    assert post(f"{finding['id']}/label", {"verdict": "right", "cause": "right", "fix": "weak"}).status_code == 200
    assert BrainOutput.objects.get(pk=f.pk).status == findings.OPEN                    # an audit decides nothing
    facts = [m for m in Activity.objects.filter(kind=activity.BRAIN_AUDIT_LABELLED).values_list("meta", flat=True)]
    assert {(m["kind"], m.get("caught"), m.get("fix")) for m in facts} == {("session", 1, None), ("finding", None, "weak")}
    parts = {p["key"]: p for p in c.get("/api/w/acme/brain/progress", **ada).json()["parts"]}
    assert parts["caught"]["now"] == {"count": 1, "of": 3} and parts["fix"]["now"] == {"count": 0, "of": 1}


def test_an_audit_is_the_agents_own_never_a_persons_or_anothers(w):
    a = _audit(w)
    for who in ("owner", "alice"):
        c = Client()
        c.force_login(w[who])
        assert c.get("/api/w/acme/brain/audits").json()["pending"] == []
        assert c.post(f"/api/w/acme/brain/audits/{a.pk}/label", {"verdict": "none"}, content_type=J).status_code == 404
    with pytest.raises(audits.AuditError):
        audits.label(a, by=w["owner"], verdict="none")
    c = Client()
    c.force_login(w["alice"])                               # an editor manages no learning here: no count is hers to read
    assert all(p["now"]["of"] == 0 for p in c.get("/api/w/acme/brain/progress").json()["parts"])


@pytest.mark.parametrize("said", [
    {"verdict": "right"}, {"verdict": "issues"}, {"verdict": "issues", "issues": 1, "issue_types": ["vibes"]},
    {"verdict": "issues", "issues": 1, "issue_types": ["friction", "wrong_fact"]},
    {"verdict": "issues", "issues": 99, "issue_types": ["friction"]}])
def test_a_session_label_is_a_count_and_known_kinds(w, said):
    with pytest.raises(audits.AuditError):
        audits.label(_audit(w), by=w["ada"].user, **said)


def test_what_learning_did_after_the_cut_off_does_not_count(w):
    in_time, late = _session(w, IN_BEFORE), _session(w, IN_BEFORE)
    _read(w, in_time, IN_BEFORE + dt.timedelta(days=1))
    _read(w, late, IN_WEEK)
    _cites(in_time, _finding(w, 1, IN_BEFORE))             # an old finding, seen again there too late
    got = [audits.label(_audit(w, source=s, before=True), by=w["ada"].user, verdict="issues", issues=2,
                        issue_types=["friction"]) for s in (in_time, late)]
    assert [a.answers for a in got] == [{"issues": 2, "read": True, "caught": 0}, {"issues": 2, "read": False}]


def _done(w, n, before, issues, read=True, caught=0):
    for i in range(n):
        bad = i < issues
        answers = {"issues": int(bad), "read": read, **({"caught": int(i < caught)} if bad and read else {})}
        _audit(w, before=before, verdict="issues" if bad else "none", answers=answers, labelled_at=NOW)


def test_progress_compares_the_latest_rounds_now_and_before_and_says_when_it_cannot_tell(w):
    empty = progress.progress(["acme"], NOW)
    assert empty["week"] is None and {p["verdict"] for p in empty["parts"]} == {"too_few"}
    _done(w, 40, False, issues=10, caught=9)
    _done(w, 40, True, issues=30, caught=10)
    BrainAudit.objects.create(capability=w["sys"], workspace=w["ws"], kind="session", source=_session(w), frame=1, drawn=1,
                              labeller=w["ada"].user, week=WEEK - dt.timedelta(weeks=1), verdict="none", labelled_at=NOW,
                              answers={"issues": 0, "read": False})
    _audit(w)                                                                # still waiting for its label
    got = progress.progress(["acme"], NOW)
    parts = {p["key"]: p for p in got["parts"]}
    assert (got["week"], got["waiting"]) == (WEEK, 1)
    assert (parts["problems"]["now"], parts["problems"]["before"]) == ({"count": 10, "of": 40}, {"count": 30, "of": 40})
    assert parts["problems"]["verdict"] == "improved"                       # fewer is better
    assert parts["read"]["verdict"] == "no_change"
    assert parts["caught"]["verdict"] == "too_few"                          # ten problems now
    assert parts["problems"]["earlier"] == [{"week": WEEK - dt.timedelta(weeks=1), "count": 0, "of": 1}]
    assert progress.progress(["elsewhere"], NOW)["week"] is None


def test_sessions_a_person_wrote_in_are_counted_apart_from_those_an_agent_ran_alone(w):
    _audit(w, verdict="issues", answers={"issues": 2, "read": True, "caught": 1}, labelled_at=NOW)
    for read in (True, False):
        BrainAudit.objects.create(capability=w["sys"], workspace=w["ws"], kind="session", source=_session(w, typed=False), frame=1,
                                  drawn=1, labeller=w["ada"].user, week=WEEK, verdict="issues", labelled_at=NOW,
                                  answers={"issues": 3, "read": read, "caught": 0})
    person, alone = progress.progress(["acme"], NOW)["by_driver"]
    assert person == {"person": True, "problems": {"count": 1, "of": 1}, "read": {"count": 1, "of": 1}, "caught": {"count": 1, "of": 2}}
    assert alone == {"person": False, "problems": {"count": 2, "of": 2}, "read": {"count": 1, "of": 2}, "caught": {"count": 0, "of": 3}}


def test_a_part_that_got_worse_says_so(w):
    _done(w, 40, False, issues=30)
    _done(w, 40, True, issues=10)
    assert next(p for p in progress.progress(["acme"], NOW)["parts"] if p["key"] == "problems")["verdict"] == "worse"


def test_runs_that_went_well_are_counted_by_their_week(w):
    BrainRun.objects.all().delete()
    for at, state in ((IN_WEEK, BrainRun.DONE), (IN_WEEK, BrainRun.FAILED), (IN_BEFORE, BrainRun.DONE), (NOW, BrainRun.DONE)):
        r = BrainRun.objects.create(capability=w["sys"], subject_type="system", subject="acme", purpose="learn",
                                    scope="acme", state=state)
        BrainRun.objects.filter(pk=r.pk).update(created_at=at)
    runs = next(p for p in progress.progress(["acme"], NOW)["parts"] if p["key"] == "runs")
    assert (runs["now"], runs["before"]) == ({"count": 1, "of": 2}, {"count": 1, "of": 1})


def test_pulse_estimates_precision_recall_incidence_and_calibration_from_weighted_labels(w):
    now = dt.datetime(2026, 12, 17, 12, tzinfo=dt.UTC)
    at = now - dt.timedelta(days=1)

    def label(meta):
        activity.emit(activity.BRAIN_AUDIT_LABELLED, workspace="acme", at=at, ref=f"x{Activity.objects.count()}",
                      meta=meta)

    label({"kind": "finding", "verdict": "right", "weight": 3.0, "confidence": 0.9})
    label({"kind": "finding", "verdict": "wrong", "weight": 1.0, "confidence": 0.8})
    label({"kind": "finding", "verdict": "unsure", "weight": 5.0, "confidence": 0.5})       # counts nowhere
    label({"kind": "finding", "verdict": "wrong", "weight": 9.0, "confidence": 0.8, "before": True})     # nor does this
    label({"kind": "session", "verdict": "issues", "weight": 2.0, "issues": 2, "read": True, "caught": 1})
    label({"kind": "session", "verdict": "issues", "weight": 2.0, "issues": 2, "read": False})
    label({"kind": "session", "verdict": "none", "weight": 4.0, "issues": 0, "read": True})
    c = count(["acme"], weeks.recent(1, now=now))[weeks.recent(1, now=now)[0].key]
    m = measures.BY_KEY
    assert m["audit_precision_pct"].value(c, None) == 75.0            # 3 right of 4 weighted
    assert m["audit_recall_pct"].value(c, None) == 50.0               # one of the two in the session Brain had read
    assert m["audit_incidence"].value(c, None) == 1.0                 # 8 weighted problems over 8 weighted sessions
    assert m["audit_brier"].value(c, None) == round((3 * 0.01 + 1 * 0.64) / 4, 3)


def test_the_labeller_is_shown_no_quote_from_a_session_they_may_not_open(w, monkeypatch):
    opened, private = _session(w), _session(w)
    out = _finding(w, 1)
    _cites(opened, out), _cites(private, out)
    BrainOutput.objects.filter(pk=out.pk).update(body={"evidence": [
        {"source": opened.pk, "quote": "open words"}, {"source": private.pk, "quote": "PRIVATE WORDS"}, {"quote": "whose?"}]})
    _readable(monkeypatch, lambda sid: sid == opened.session_id)
    a = _audit(w, kind="finding", output=BrainOutput.objects.get(pk=out.pk))
    assert _audit_out(a)["evidence"] == ["open words"]


# ---- problems, improvements and ideas, told apart ----------------------------------------------------------------------

def _improvement(w, i, at=IN_WEEK, **kw):
    o = _finding(w, i, at)
    BrainOutput.objects.filter(pk=o.pk).update(body={**o.body, "type": "design", "signal": "improvement"}, **kw)
    return BrainOutput.objects.get(pk=o.pk)


def _parts():
    return {p["key"]: p for p in progress.progress(["acme"], NOW)["parts"]}


def test_improvements_are_drawn_apart_so_that_a_few_among_many_problems_are_still_judged(w, monkeypatch):
    _readable(monkeypatch)
    monkeypatch.setattr(audits, "FINDINGS", 3)
    src = _session(w, NOW)
    better = _improvement(w, 99)
    _cites(src, better)
    for i in range(8):
        _cites(src, _finding(w, i))
    audits.draw(NOW)
    rows = BrainAudit.objects.filter(kind="finding").select_related("output")
    assert [(a.frame, a.drawn) for a in rows if a.output_id == better.pk] == [(1, 1)]
    assert [(a.frame, a.drawn) for a in rows if a.output_id != better.pk] == [(8, 3)] * 3


def test_a_judged_finding_counts_only_for_its_own_kind(w):
    for out, verdict, fix in ((_finding(w, 1), "right", "right"), (_finding(w, 2), "wrong", ""),
                              (_improvement(w, 3), "right", "weak")):
        _audit(w, kind="finding", output=out, verdict=verdict, labelled_at=NOW,
               answers={"cause": "right", "fix": fix} if fix else {})
    parts = _parts()
    assert (parts["real"]["now"], parts["fix"]["now"]) == ({"count": 1, "of": 2}, {"count": 1, "of": 1})
    assert (parts["imp_real"]["now"], parts["imp_fix"]["now"]) == ({"count": 1, "of": 1}, {"count": 0, "of": 1})
    assert {p["about"] for k, p in parts.items() if k.startswith("imp_")} == {"improvements"}


def test_an_improvement_a_session_needed_is_asked_for_though_nothing_went_wrong(w):
    src = _session(w)
    _read(w, src)
    _cites(src, _improvement(w, 1))
    a = audits.label(_audit(w, source=src), by=w["ada"].user, verdict="none", improvements=2)
    assert audits.waits_for_match(a) and _parts()["imp_caught"]["now"]["of"] == 0         # not finished yet
    with pytest.raises(audits.AuditError):
        audits.match(a, by=w["ada"].user, improvements_caught=3)
    with pytest.raises(audits.AuditError):
        audits.match(a, by=w["ada"].user, caught=1)                                       # it named no problem
    assert audits.match(a, by=w["ada"].user, improvements_caught=1).answers == {
        "issues": 0, "read": True, "improvements": 2, "improvements_caught": 1}
    parts = _parts()
    assert (parts["imp_caught"]["now"], parts["caught"]["now"]) == ({"count": 1, "of": 2}, {"count": 0, "of": 0})
    assert parts["problems"]["now"] == {"count": 0, "of": 1}


def test_improvements_nobody_was_asked_about_are_counted_nowhere_and_missed_ones_are(w):
    old, missed = _session(w), _session(w)
    _read(w, old), _read(w, missed)
    audits.label(_audit(w, source=old), by=w["ada"].user, verdict="none")                 # a label from before the question
    assert audits.label(_audit(w, source=missed), by=w["ada"].user, verdict="none", improvements=1).answers[
        "improvements_caught"] == 0
    assert _parts()["imp_caught"]["now"] == {"count": 0, "of": 1}
    with pytest.raises(audits.AuditError):
        audits.label(_audit(w, kind="finding", output=_finding(w, 1)), by=w["ada"].user, verdict="wrong", improvements=1)
    with pytest.raises(audits.AuditError):                                                # an improvement is no problem
        audits.label(_audit(w), by=w["ada"].user, verdict="issues", issues=1, issue_types=["improvement"])


def test_an_improvement_helped_when_the_number_it_named_moved(w, monkeypatch):
    done = {"status": "done", "status_at": NOW - dt.timedelta(days=20)}
    up, flat, unsaid, broke = (_improvement(w, 1, **done), _improvement(w, 2, **done), _improvement(w, 3, **done), _finding(w, 4))
    BrainOutput.objects.filter(pk=broke.pk).update(**done)
    word = {up.pk: "improved", flat.pk: "no_change", unsaid.pk: "too_few", broke.pk: "improved"}
    monkeypatch.setattr(progress.outcomes, "checks", lambda rows, now=None: {
        o.pk: {"verdict": word[o.pk], "derived": False} for o in rows})
    assert _parts()["imp_helped"]["now"] == {"count": 1, "of": 2}


def test_what_became_of_what_was_raised_is_told_by_kind_and_only_of_what_the_reader_may_read(w):
    _finding(w, 1), _improvement(w, 2, status="done"), _improvement(w, 3, status="dismissed"), _improvement(w, 4)
    _improvement(w, 5, status="duplicate")
    idea = _finding(w, 6)
    BrainOutput.objects.filter(pk=idea.pk).update(kind="idea")
    got = {f["kind"]: {x["week"]: x for x in f["weeks"]} for f in progress.found(BrainOutput.objects.all(), NOW)}
    assert len(got["ideas"]) == progress.FOUND_WEEKS
    assert got["improvements"][WEEK] == {"week": WEEK, "raised": 3, "taken_up": 1, "declined": 1, "waiting": 1}
    assert got["problems"][WEEK]["raised"] == got["ideas"][WEEK]["waiting"] == 1

    def raised(who):
        c = Client()
        c.force_login(w[who])
        return sum(x["raised"] for f in c.get("/api/w/acme/brain/progress").json()["found"] for x in f["weeks"])
    BrainOutput.objects.update(created_at=dt.datetime.now(dt.UTC))
    assert raised("owner") > 0 and raised("alice") == 0


def test_the_right_place_is_counted_over_both_kinds_and_only_where_it_was_asked(w):
    me = {"by": w["ada"].user, "verdict": "right", "cause": "right", "fix": "right"}
    drawn = lambda out: _audit(w, kind="finding", output=out)  # noqa: E731
    audits.label(drawn(_finding(w, 1)), **me, place="right")
    audits.label(drawn(_improvement(w, 2)), **me, place="none")
    audits.label(drawn(_finding(w, 3)), **me, place="unsure")
    assert audits.label(drawn(_finding(w, 4)), **me).answers == {"cause": "right", "fix": "right"}
    assert _parts()["place"]["now"] == {"count": 1, "of": 2} and _parts()["place"]["about"] == "all"
    with pytest.raises(audits.AuditError):
        audits.label(drawn(_finding(w, 5)), **me, place="nearly")
    with pytest.raises(audits.AuditError):
        audits.label(_audit(w, source=_session(w)), by=w["ada"].user, verdict="none", place="right")
