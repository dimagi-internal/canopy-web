"""One finding for one problem, shown wherever it belongs: two project learners' findings about one subject are told to
each other's runs and merged, until somebody says they are two (`apps/brain/alike.py`), and a finding names the other projects and
the specialty's skills it is about (`apps/brain/concerns.py`). Neither lets anybody read more than they could."""
from __future__ import annotations

import pytest

from apps.agents.models import Agent, AgentProject
from apps.brain import alike, associate, cascade, concerns, context, emit, findings, outputs, reading, registry, sources
from apps.brain.knowledge import project as graph
from apps.brain.models import (
    BrainCapability,
    BrainOutput,
    BrainRun,
    BrainRunRead,
    BrainSource,
    KnowledgeAssertion,
    KnowledgeEntity,
    LearningConsent,
    LookAlike,
    OutputLineage,
    RevocationNotice,
)
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.events.models import Activity
from apps.harness.models import Turn
from apps.mcp.models import MCPAuditLog
from apps.workspaces.models import Workspace
from apps.workspaces.models import WorkspaceMembership as M
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.brain_world import member, reads, said, user
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
OUTPUTS = "/api/w/connect/brain/outputs/"


@built_once
def w():
    registry.ensure_builtin()
    jj, editor, alice, bob = (user(n) for n in ("jj", "editor", "alice", "bob"))
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj)
    member(jj, connect, M.OWNER)
    for u in (editor, alice, bob):
        member(u, connect)
        LearningConsent.objects.create(user=u, classes=["project", "system"])
    reads(connect)
    ada = Agent.objects.create(slug="ada", name="Ada", owner=jj, workspace=connect)
    registry.ensure_learners()
    for slug in ("project-learning", "team-learning", "system-learning"):
        registry.update(BrainCapability.objects.get(slug=slug), by=jj, enabled=True, operators=[ada],
                        entry="/canopy:brain-learn")
    out = {"jj": jj, "editor": editor, "alice": alice, "bob": bob, "connect": connect, "ada": ada}
    for n, (handle, kind) in enumerate((("water", "project"), ("roads", "project"), ("tester", "specialty"))):
        out[handle] = AgentProject.objects.create(agent=ada, ext_id=f"P{n}", name=handle.title(), handle=handle, kind=kind,
                                                  workspace=connect, status=AgentProject.ACTIVE, owner_user=editor)
    return out


def _session(w, who, *projects, loads=(), chat=False):
    s = said(Session.objects.create(workspace=w["connect"], created_by=who, origin=Session.ORIGIN_WEB, title="t"), who)
    for p in projects:
        associate.put(sources.for_session(s), p, how="dispatched", tier="core")
    if loads:
        of = {"chat_session": s} if chat else {"agent": w["ada"], "canopy_session": s}
        turn = Turn.objects.create(**of, origin=Turn.ORIGIN_API, prompt="p", idempotency_key=str(s.pk))
        for project, skill in loads:
            MCPAuditLog.objects.create(tool="project_skill", ok=True, args_summary=f"{project.address} {skill}",
                                       turn_id=str(turn.pk))
    return s


def _run(w, slug, project=None):
    cap = BrainCapability.objects.get(slug=slug)
    return BrainRun.objects.create(capability=cap, purpose=cap.purposes[0], scope="connect",
                                   subject_type="project" if project else "system",
                                   subject=str(project.pk) if project else "")


def _emit(run, title, kind, summary="", facts=None, cite=None, **kw):
    """Read all that is due, then emit `title` citing `cite` (sessions), or all of it."""
    reading.read_next(run, limit=10)
    got = BrainSource.objects.filter(pk__in=run.reads.values("source"))
    ids = [s.pk for s in got if cite is None or s.session in cite]
    return emit.emit(run, kind=kind, title=title, source_ids=ids,
                     body={"summary": summary} | ({"facts": facts} if facts else {}), **kw)


SAY = "The weekly export stops when one site has no visits, so the report misses that site"


def _pair(w):
    """One problem, found by both of a project's learners from the same session."""
    s = _session(w, w["alice"], w["water"])
    a = _emit(_run(w, "project-learning", w["water"]), "The weekly export stops on a site with no visits", "task", SAY)
    b = _emit(_run(w, "team-learning", w["water"]), "Weekly export stops when a site has no visits", "risk", SAY)
    return s, a, b


def _get(u, out):
    r = _client(u).get(f"{OUTPUTS}{out.pk}")
    assert r.status_code == 200, r.content
    return r.json()


def _post(u, out, what, **body):
    return _client(u).post(f"{OUTPUTS}{out.pk}/{what}", body, content_type="application/json")


# ---- merged by itself, and taken apart ----------------------------------------------------------------------------

def _now(*outs):
    for o in outs:
        o.refresh_from_db()
    return outs


def _rests_on(out):
    return {(r.source_id, r.cited) for r in OutputLineage.objects.filter(output_id=str(out.pk))}


def _counts(out):
    return {source for source, cited in _rests_on(out) if cited}


def test_two_learners_findings_of_one_problem_merge_by_themselves_and_say_so(w):
    _, a, b = _pair(w)
    assert alike.look() == 1 and alike.look() == 0
    _now(a, b)
    assert (a.status, b.status, b.merged_into_id, a.seen, b.status_by) == ("open", "duplicate", a.pk, 2, None)
    got = _get(w["editor"], a)
    assert got["took_in"] == [{"id": b.pk, "learner": "team-learning", "title": b.title, "by_itself": True, "may_split": True}]
    assert got["looks_like"] == [] and not LookAlike.objects.exists()
    assert not Activity.objects.filter(kind="brain.finding.decided").exists()         # nobody decided anything


def test_one_taken_out_again_is_as_it_was_and_never_merged_again(w):
    s, other = _session(w, w["alice"], w["water"]), _session(w, w["bob"], w["water"])
    a = _emit(_run(w, "project-learning", w["water"]), "The weekly export stops on a site with no visits", "task", SAY, cite=[s])
    b = _emit(_run(w, "team-learning", w["water"]), "Weekly export stops when a site has no visits", "risk", SAY)
    for out, mine in ((a, "a"), (b, "b")):
        BrainOutput.objects.filter(pk=out.pk).update(body={**out.body, "examples": ["both", mine]})
    _now(a, b)
    before = [(o.status, o.seen, o.body, o.sightings, o.last_seen_at, _counts(o)) for o in (a, b)]
    assert alike.look() == 1
    _now(a, b)
    assert a.body["examples"] == ["both", "a", "b"] and _counts(a) != before[0][5]
    stranger = user("stranger")
    assert _post(stranger, a, "apart", other=b.pk).status_code == 404
    got = _post(w["editor"], a, "apart", other=b.pk)
    assert got.status_code == 200 and got.json()["took_in"] == []
    _now(a, b)
    assert [(o.status, o.seen, o.body, o.sightings, o.last_seen_at, _counts(o)) for o in (a, b)] == before
    assert len(_rests_on(a)) == 2                          # words written meanwhile may be from the other: it still bounds it
    assert (b.merged_into_id, b.merge_took) == (None, {}) and other
    assert alike.look() == 0 and _get(w["editor"], a)["looks_like"] == []
    assert LookAlike.objects.get().apart_by == w["editor"]


def test_what_was_seen_after_the_merge_stays_when_one_is_taken_out(w):
    first = _session(w, w["alice"], w["water"])
    a = _emit(_run(w, "project-learning", w["water"]), "The weekly export stops on a site with no visits", "task", SAY, key="export")
    b = _emit(_run(w, "team-learning", w["water"]), "Weekly export stops when a site has no visits", "risk", SAY)
    alike.look()
    BrainRun.objects.update(state=BrainRun.DONE)
    later = _session(w, w["bob"], w["water"])
    again = _emit(_run(w, "project-learning", w["water"]), "The weekly export still stops", "task", SAY, key="export", cite=[later])
    assert again.pk == a.pk
    findings.split(a, b, by=w["editor"])
    _now(a, b)
    assert (a.title, a.seen, b.seen, b.status) == ("The weekly export still stops", 2, 1, "open")
    assert {x for x, cited in _rests_on(a) if cited} == {sources.for_session(first).pk, sources.for_session(later).pk}


def test_taking_one_out_leaves_what_another_merged_one_rests_on(w):
    """A session both brought still reaches the finding, or its people could not take their words out of it."""
    s, a, b = _pair(w)
    findings.merge(a, b, by=w["jj"])
    extra = _session(w, w["bob"], w["water"])
    BrainRun.objects.update(state=BrainRun.DONE)
    c = _emit(_run(w, "team-learning", w["water"]), "Export dies", "risk", SAY, cite=[extra])
    findings.merge(a, c, by=w["jj"])
    findings.split(a, b, by=w["jj"])
    assert (sources.for_session(extra).pk, True) in _rests_on(a)
    with pytest.raises(findings.MergeRefusedError):
        findings.split(a, b, by=w["jj"])
    findings.merge(b, a, by=w["jj"])
    with pytest.raises(findings.MergeRefusedError):                             # `a` is in `b` now: `b` first
        findings.split(a, c, by=w["jj"])


def test_two_said_to_be_different_never_meet_in_a_third(w):
    _, a, b = _pair(w)
    alike.look()
    findings.split(a, b, by=w["jj"])
    c = BrainOutput.objects.create(capability=b.capability, workspace=b.workspace, subject_type=b.subject_type,
                                   subject=b.subject, kind="practice", title=b.title, body=b.body, run=b.run)
    for row in OutputLineage.objects.filter(output_id=str(b.pk)):
        OutputLineage.objects.create(output_kind="brain.output", output_id=str(c.pk), source=row.source, cited=True)
    findings.merge(c, b, by=w["jj"])
    assert alike.look() == 0 and _now(a, c)[0].status == "open"


def test_a_session_out_of_the_count_is_out_of_it_again_after_a_merge_is_undone(w):
    s, a, b = _pair(w)
    source = sources.for_session(s).pk
    note = {"source": source, "why": "only read the finding", "at": "2026-01-01", "through": 1}
    BrainOutput.objects.filter(pk=a.pk).update(body={**a.body, "uncounted": [note]})
    OutputLineage.objects.filter(output_id=str(a.pk)).update(cited=False)
    findings.merge(a, b, by=w["jj"])
    assert _counts(a) == {source} and "uncounted" not in _now(a)[0].body
    findings.split(a, b, by=w["jj"])
    assert _counts(a) == set() and _now(a)[0].body["uncounted"] == [note]


def test_a_sighting_uncounted_while_merged_is_not_taken_away_twice(w):
    _, a, b = _pair(w)
    findings.merge(a, b, by=w["jj"])
    _now(a, b)
    BrainOutput.objects.filter(pk=a.pk).update(seen=1, sightings=[x for x in a.sightings if x not in b.sightings])
    findings.split(a, b, by=w["jj"])
    assert [o.seen for o in _now(a, b)] == [1, 1]


def test_the_graph_knows_them_as_two_again(w):
    _, a, b = _pair(w)
    BrainOutput.objects.filter(pk__in=[a.pk, b.pk]).update(kind="pattern")           # a kind the graph holds
    _now(a, b)
    graph.sync()
    findings.merge(a, b, by=w["jj"])
    graph.sync()
    entity = KnowledgeEntity.objects.get(merged_into__isnull=False)
    findings.split(a, b, by=w["jj"])
    graph.sync()
    entity.refresh_from_db()
    assert entity.merged_into_id is None
    said = KnowledgeAssertion.objects.filter(origin=f"output:{b.pk}", superseded_at__isnull=True)
    assert said and {x.subject_id for x in said} == {entity.pk}


def test_the_one_taken_up_is_kept_else_the_surer_and_two_taken_up_are_offered(w):
    _, a, b = _pair(w)
    BrainOutput.objects.filter(pk=b.pk).update(judgment={"confidence": 0.9})
    alike.look()
    assert [o.status for o in _now(a, b)] == ["duplicate", "open"]
    findings.split(b, a, by=w["jj"])
    LookAlike.objects.all().delete()
    BrainOutput.objects.filter(pk=a.pk).update(status="accepted")
    alike.look()
    assert [o.status for o in _now(a, b)] == ["accepted", "duplicate"]
    findings.split(a, b, by=w["jj"])
    LookAlike.objects.all().delete()
    BrainOutput.objects.filter(pk=b.pk).update(status="accepted")
    assert alike.look() == 0
    [on_a], [on_b] = _get(w["editor"], a)["looks_like"], _get(w["editor"], b)["looks_like"]
    assert (on_a["id"], on_a["learner"], on_a["may_merge"], on_b["id"]) == (b.pk, "team-learning", True, a.pk)
    assert _post(w["editor"], b, "apart", other=a.pk).json()["looks_like"] == []
    assert alike.look() == 0 and _get(w["editor"], a)["looks_like"] == []


def test_keeping_apart_two_that_were_never_offered_is_refused(w):
    _, a, b = _pair(w)
    assert _post(w["editor"], a, "apart", other=b.pk).status_code == 422


def test_two_problems_of_one_session_and_one_problem_of_two_sessions_are_not_offered(w):
    first, second = _session(w, w["alice"], w["water"]), _session(w, w["bob"], w["water"])
    mine, team = _run(w, "project-learning", w["water"]), _run(w, "team-learning", w["water"])
    _emit(mine, "The weekly export stops on a site with no visits", "task", SAY, cite=[first])
    _emit(team, "Nobody answers partner questions on Fridays", "risk", "Two questions waited until Monday", cite=[first])
    _emit(team, "Weekly export stops when a site has no visits", "practice", SAY, cite=[second])
    assert alike.look() == 0


def test_a_finding_about_another_project_or_read_by_others_is_never_one_with_it(w):
    _, a, b = _pair(w)
    BrainOutput.objects.filter(pk=b.pk).update(subject=str(w["roads"].pk))
    b.refresh_from_db()
    with pytest.raises(findings.MergeRefusedError):
        findings.merge(a, b, by=w["jj"])
    BrainOutput.objects.filter(pk=b.pk).update(subject=a.subject)
    BrainCapability.objects.filter(slug="team-learning").update(audience=["workspace_owners"])
    b = BrainOutput.objects.get(pk=b.pk)
    assert not alike.same_readers(a, b) and alike.look() == 0
    with pytest.raises(findings.MergeRefusedError):
        findings.merge(a, b, by=w["jj"])


# ---- consent follows what was merged ------------------------------------------------------------------------------

def _deny(who, learner):
    LearningConsent.objects.filter(user=who).update(standing_rules=[{"capability": learner}])


def test_stopping_the_other_learner_reaches_what_it_was_merged_into(w):
    _, a, b = _pair(w)
    findings.merge(a, b, by=w["jj"])
    assert OutputLineage.objects.get(output_id=str(a.pk)).learners == [["team-learning", "team"]]
    _deny(w["alice"], "team-learning")
    cascade.sweep()
    a.refresh_from_db()
    assert a.state == BrainOutput.WITHDRAWN and not a.title
    assert set(RevocationNotice.objects.values_list("capability_slug", flat=True)) == {"project-learning", "team-learning"}


def test_a_finding_does_not_merge_into_a_learner_that_may_not_read_what_it_rests_on(w):
    _, a, b = _pair(w)
    _deny(w["alice"], "project-learning")
    with pytest.raises(findings.MergeRefusedError, match="may not learn from"):
        findings.merge(a, b, by=w["jj"])
    assert not OutputLineage.objects.filter(output_id=str(a.pk)).exclude(learners=[]).exists()


def test_a_repeat_by_key_goes_to_the_finding_it_was_merged_into_only_while_that_learner_may_read_it(w):
    _session(w, w["alice"], w["water"])
    a = _emit(_run(w, "project-learning", w["water"]), "one", "task", SAY)
    b = _emit(_run(w, "team-learning", w["water"]), "two", "risk", SAY, key="k")
    findings.merge(a, b, by=w["jj"])
    BrainRun.objects.update(state=BrainRun.DONE)
    _session(w, w["alice"], w["water"])
    again = _run(w, "team-learning", w["water"])
    assert _emit(again, "two again", "risk", SAY, key="k").pk == a.pk
    BrainRun.objects.update(state=BrainRun.DONE)
    _deny(w["bob"], "project-learning")
    _session(w, w["bob"], w["water"])
    new = _emit(_run(w, "team-learning", w["water"]), "two once more", "risk", SAY, key="k")
    cascade.sweep()
    a.refresh_from_db()
    assert new.pk not in (a.pk, b.pk) and (a.state, a.title) == (BrainOutput.ACTIVE, "one")


def test_someone_who_joined_before_the_second_read_is_reached_in_the_merged_finding(w):
    s = _session(w, w["alice"], w["water"])
    a = _emit(_run(w, "project-learning", w["water"]), "one", "task", SAY)
    SessionParticipant.objects.create(session=s, user=w["bob"])
    sources.for_session(s)
    b = _emit(_run(w, "team-learning", w["water"]), "two", "risk", SAY)
    findings.merge(a, b, by=w["jj"])
    assert OutputLineage.objects.get(output_id=str(a.pk)).participant_scope == sorted([w["alice"].pk, w["bob"].pk])
    _deny(w["bob"], "team-learning")
    cascade.sweep()
    a.refresh_from_db()
    assert a.state == BrainOutput.WITHDRAWN


def test_someone_who_joined_before_a_repeat_is_reached_in_it(w):
    s = _session(w, w["alice"], w["water"])
    a = _emit(_run(w, "project-learning", w["water"]), "one", "task", SAY, key="k")
    BrainRun.objects.update(state=BrainRun.DONE)
    SessionParticipant.objects.create(session=s, user=w["bob"])
    source = sources.for_session(s)
    again = _run(w, "project-learning", w["water"])
    BrainRunRead.objects.create(run=again, source=source)
    SessionParticipant.objects.create(session=s, user=user("carol"))       # joined after it was read, and never agreed
    sources.for_session(s)
    findings.fold(a, again, title="one", body={}, cited=[source.pk], judged=None)
    assert OutputLineage.objects.get(output_id=str(a.pk)).participant_scope == sorted([w["alice"].pk, w["bob"].pk])
    cascade.sweep()
    a.refresh_from_db()
    assert a.state == BrainOutput.ACTIVE


def test_the_owner_of_an_unattended_session_bounds_a_merge_too(w):
    _, a, b = _pair(w)
    OutputLineage.objects.filter(output_id=str(b.pk)).update(participant_scope=[])
    _deny(w["alice"], "project-learning")
    with pytest.raises(findings.MergeRefusedError, match="may not learn from"):
        findings.merge(a, b, by=w["jj"])


# ---- told to runs -------------------------------------------------------------------------------------------------

def test_a_run_is_told_of_the_other_learners_finding_and_adds_to_it(w):
    s = _session(w, w["alice"], w["water"])
    a = _emit(_run(w, "project-learning", w["water"]), "The export stops", "task", SAY)
    team = _run(w, "team-learning", w["water"])
    assert context.document(team)["others_findings"] == [
        {"id": a.pk, "lane": "", "learner": "project-learning", "kind": "task", "title": "The export stops"}]
    assert any(f"#{a.pk} (project-learning, task)" in line for line in context.prompt_lines(team))
    got = _emit(team, "Export stops", "risk", "other words", same_as=a.pk,
                facts=[{"predicate": "about", "object": "agent:ada"}])
    assert got.folded and got.pk == a.pk and BrainOutput.objects.count() == 1
    a.refresh_from_db()
    assert (a.title, a.body["summary"], a.seen) == ("The export stops", SAY, 2)
    assert OutputLineage.objects.get(source__session=s).learners == [["team-learning", "team"]]


def test_a_run_is_not_told_what_rests_on_a_session_closed_to_its_learner(w):
    _session(w, w["alice"], w["water"])
    a = _emit(_run(w, "project-learning", w["water"]), "The export stops", "task", SAY)
    _deny(w["alice"], "team-learning")
    _session(w, w["bob"], w["water"])
    team = _run(w, "team-learning", w["water"])
    assert context.document(team)["others_findings"] == []
    with pytest.raises(emit.EmitRefusedError, match="not an open"):
        _emit(team, "Export stops", "risk", same_as=a.pk)


def test_a_run_that_read_what_the_other_learner_may_not_does_not_add_to_its_finding(w):
    _session(w, w["alice"], w["water"])
    a = _emit(_run(w, "project-learning", w["water"]), "The export stops", "task", SAY)
    _deny(w["bob"], "project-learning")
    _session(w, w["bob"], w["water"])
    with pytest.raises(emit.EmitRefusedError, match="may add to"):
        _emit(_run(w, "team-learning", w["water"]), "Export stops", "risk", same_as=a.pk)
    cascade.sweep()
    a.refresh_from_db()
    assert a.state == BrainOutput.ACTIVE


# ---- what it also concerns ----------------------------------------------------------------------------------------

def _listed(u, project):
    r = _client(u).get(OUTPUTS, {"project": project.address})
    assert r.status_code == 200, r.content
    return [o["id"] for o in r.json()]


def _about(w, *objects):
    return [{"predicate": "about", "object": o} for o in objects]


def test_a_finding_shows_on_each_project_and_specialty_it_names(w):
    _session(w, w["alice"], w["water"], w["roads"], loads=[(w["tester"], "plan-a-test")])
    run = _run(w, "project-learning", w["water"])
    [page] = reading.read_next(run, limit=5)["sources"]
    skill = f"skill:{w['tester'].pk}/plan-a-test"
    assert {n["object"]: n["name"] for n in page["may_name"]} == {
        f"project:{w['water'].pk}": "Water", f"project:{w['roads'].pk}": "Roads", skill: "Tester: plan-a-test"}
    out = _emit(run, "The test plan skips empty sites", "task", SAY,
                facts=_about(w, f"project:{w['roads'].pk}", skill))
    ten_times = AgentProject.objects.create(pk=w["roads"].pk * 10, agent=w["ada"], ext_id="P9", name="Other", handle="other",
                                            workspace=w["connect"], status=AgentProject.ACTIVE)
    assert _listed(w["editor"], ten_times) == []
    for p in ("water", "roads", "tester"):
        assert _listed(w["editor"], w[p]) == [out.pk], p
    got = _get(w["editor"], out)
    assert [(c["type"], c["name"], c["url"]) for c in got["concerns"]] == [
        ("project", "Roads", w["roads"].url), ("skill", "Tester: plan-a-test", w["tester"].url)]
    assert "facts" not in got["body"]


def test_naming_a_project_opens_the_finding_to_nobody_and_tells_no_name_a_reader_may_not_have(w):
    _session(w, w["alice"], w["water"], w["roads"], loads=[(w["tester"], "plan-a-test")])
    out = _emit(_run(w, "project-learning", w["water"]), "t", "task", SAY,
                facts=_about(w, f"project:{w['roads'].pk}", f"skill:{w['tester'].pk}/plan-a-test"))
    AgentProject.objects.filter(pk__in=[w["roads"].pk, w["tester"].pk]).update(
        visibility=AgentProject.PERSONAL, owner_user=w["jj"])
    assert _get(w["editor"], out)["concerns"] == []
    AgentProject.objects.filter(pk__in=[w["roads"].pk, w["tester"].pk]).update(visibility=AgentProject.WORKSPACE)
    AgentProject.objects.filter(pk=w["water"].pk).update(visibility=AgentProject.PERSONAL, owner_user=w["jj"])
    assert not outputs.visible_to(w["editor"]).filter(pk=out.pk).exists()
    assert _listed(w["editor"], w["roads"]) == [] and _listed(w["editor"], w["tester"]) == []


def test_a_skill_is_named_only_from_a_cited_session_that_loaded_it(w):
    used = _session(w, w["alice"], w["water"], loads=[(w["tester"], "plan-a-test"), (w["roads"], "not-a-specialty")])
    plain = _session(w, w["bob"], w["water"])
    talk = _session(w, w["bob"], loads=[(w["tester"], "plan-a-test")], chat=True)
    run, skill = _run(w, "project-learning", w["water"]), f"skill:{w['tester'].pk}/plan-a-test"
    assert concerns.skills_used([used.pk, plain.pk, talk.pk]) == {
        s.pk: [(w["tester"], "plan-a-test")] for s in (used, talk)}
    for cite, obj in ((plain, skill), (used, f"skill:{w['tester'].pk}/other"), (used, f"skill:{w['roads'].pk}/not-a-specialty")):
        with pytest.raises(emit.EmitRefusedError, match="loaded the skill"):
            _emit(run, "t", "task", facts=_about(w, obj), cite=[cite])
    assert _emit(run, "t", "task", facts=_about(w, skill), cite=[used]).pk


def test_a_skill_is_not_in_the_graph_and_a_closed_specialty_is_not_named(w, django_capture_on_commit_callbacks):
    _session(w, w["alice"], w["water"], loads=[(w["tester"], "plan-a-test")])
    run = _run(w, "team-learning", w["water"])
    with django_capture_on_commit_callbacks(execute=True):
        _emit(run, "t", "risk", facts=_about(w, "agent:ada", f"skill:{w['tester'].pk}/plan-a-test"))
    assert set(KnowledgeEntity.objects.values_list("type", flat=True)) >= {"agent", "project"}
    assert not KnowledgeEntity.objects.filter(type="skill").exists()
    source = BrainSource.objects.get()
    assert [n["name"] for n in concerns.named_in([source])[source.pk]] == ["Water", "Tester: plan-a-test"]
    for closed in ({"visibility": AgentProject.PERSONAL}, {"learning_people_only": True}):
        AgentProject.objects.filter(pk=w["tester"].pk).update(
            **{"visibility": AgentProject.WORKSPACE, "learning_people_only": False} | closed)
        assert [n["name"] for n in concerns.named_in([source])[source.pk]] == ["Water"]
        assert concerns.skills_of_sources([source.pk]) == set()
    AgentProject.objects.filter(pk=w["tester"].pk).update(learning_people_only=False)
    assert concerns.skills_of_sources([source.pk])
    Workspace.objects.create(slug="elsewhere", display_name="E", created_by=w["jj"])
    AgentProject.objects.filter(pk=w["tester"].pk).update(workspace="elsewhere")
    MCPAuditLog.objects.update(args_summary="elsewhere/tester plan-a-test")
    assert concerns.skills_of_sources([source.pk]) == set()


def test_a_project_that_keeps_its_learning_to_its_people_is_not_named_to_another_run(w):
    AgentProject.objects.filter(pk=w["roads"].pk).update(learning_people_only=True)
    _session(w, w["alice"], w["water"], w["roads"])
    [page] = reading.read_next(_run(w, "project-learning", w["water"]), limit=5)["sources"]
    assert [n["name"] for n in page["may_name"]] == ["Water"]


def test_what_it_concerns_only_grows_when_it_repeats_or_takes_another_in(w):
    _session(w, w["alice"], w["water"], w["roads"])
    roads, ada = f"project:{w['roads'].pk}", "agent:ada"
    a = _emit(_run(w, "project-learning", w["water"]), "one", "task", facts=_about(w, roads), key="k")
    BrainRun.objects.update(state=BrainRun.DONE)
    _session(w, w["bob"], w["water"])
    _emit(_run(w, "project-learning", w["water"]), "one again", "task", "new words", key="k")
    a.refresh_from_db()
    assert a.title == "one again" and concerns.facts_of(a.body) == _about(w, roads)
    b = _emit(_run(w, "team-learning", w["water"]), "two", "risk", facts=_about(w, ada, roads))
    kept = findings.merge(a, b, by=w["jj"])
    assert concerns.facts_of(kept.body) == _about(w, roads, ada)
