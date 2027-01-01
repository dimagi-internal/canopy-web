"""The modes of Brain (`brain.modes`): a run in the general mode reads each finished session once and asks what several
learners ask (`brain.lanes`), each only where everyone agreed, and files what it finds under those learners. The modes that
were there read as they did, beside it, so the two can be compared."""
from __future__ import annotations

import datetime as dt

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent, AgentProject
from apps.brain import (
    api_run, associate, cascade, consent, context, emit, lanes, lineage, modes, outputs, reading, registry, runs, sources, targets,
)
from apps.brain.models import (
    BrainCapability, BrainOutput, BrainRun, BrainRunArtifact, LearningConsent, OutputLineage,
)
from apps.canopy_sessions.models import Message, Session
from apps.harness.models import AgentSchedule
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.brain_world import agree, aim, brain_world, member, read_page, reads, said, user

pytestmark = pytest.mark.django_db


def _chat(w, who, text, *, project=None, closed=True, at=0):
    s = Session.objects.create(workspace=w["ws"], created_by=who, agent=w["operator"], origin=Session.ORIGIN_WEB, title=text)
    Message.objects.create(session=s, role=Message.USER, turn_index=at, plaintext=text, author={"user_id": who.pk})
    src = sources.for_session(s)
    if project is not None:
        associate.put(src, project, how="declared", tier="core")
    if closed:
        Session.objects.filter(pk=s.pk).update(status=Session.ARCHIVED)
    s.refresh_from_db()
    return src


@pytest.fixture()
def w():
    out = brain_world()
    out.pop("session").delete()
    root = user("root")
    root.is_superuser = True
    root.save()
    member(root, out["ws"])
    op = Agent.objects.create(slug="ada", name="Ada", owner=out["owner"], workspace=out["ws"], user=user("ada_login"))
    member(op.user, out["ws"])
    out.update(root=root, operator=op)
    for n in ("one", "two"):
        out[n] = AgentProject.objects.create(agent=op, ext_id=n, name=n.title(), handle=n, status=AgentProject.ACTIVE)
    learners = registry.ensure_learners()
    for slug in ("system-learning", "project-learning", "general-learning"):
        registry.update(learners[slug], operators=[op], entry="/canopy:brain-learn", enabled=True, by=root)
        out[slug] = BrainCapability.objects.get(slug=slug)
    agree(out["alice"], "project", "system")
    agree(out["bob"], "project")
    agree(out["carol"], "system")
    return out


def _start(target):
    run, why = targets.start(target)
    assert run is not None, why
    return run


def _names(run):
    return [lanes.name(x) for x in lanes.of(run)]


def _served(run):
    got = read_page(run)
    return {s["source"] for s in got["sources"]}


def _done(run):
    runs.finish(run, ok=True)
    return run


def _finding(run, lane, src, **kw):
    kind = "finding" if lane == "system-learning" else "idea"
    return emit.emit(lanes.named(run, lane), kind=kind, title=kw.pop("title", "It broke"), body={"what": "x", **kw.pop("body", {})},
                     source_ids=[src.pk], **kw)


# ---- the modes ------------------------------------------------------------------------------------------------------

def test_every_learner_has_a_mode_and_only_general_asks_others_questions(w):
    got = {c.slug: modes.mode_of(c) for c in BrainCapability.objects.all()}
    assert {s: got[s].slug for s in ("system-learning", "project-learning", "team-learning", "project-link-judge",
                                     "system-patterns", "coaching", "general-learning")} == {
        "system-learning": "system", "project-learning": "project", "team-learning": "team",
        "project-link-judge": "judge", "system-patterns": "patterns", "coaching": "person", "general-learning": "general"}
    assert [s for s, m in got.items() if m.asks] == ["general-learning"] == [s for s, m in got.items() if m.when_finished]


def test_what_each_mode_is_aimed_at(w):
    general, system, project = (w[f"{x}-learning"] for x in ("general", "system", "project"))
    assert not modes.refusal(general, None) and not modes.refusal(general, w["one"])
    assert "takes no agent" in modes.refusal(general, w["operator"]) and not modes.refusal(system, w["operator"])
    assert "aim it at a project" in modes.refusal(project, None)
    assert "does not learn about one person" in modes.refusal(general, w["alice"])


def test_a_run_of_the_old_modes_is_its_own_only_lane(w):
    src = _chat(w, w["alice"], "both", project=w["one"], closed=False)     # open still: they do not wait for the end
    run = _start(aim(w["project-learning"], w["ws"], w["one"]))
    assert run.lanes == [] and lanes.of(run) == [run] and _served(run) == {src.pk}
    with pytest.raises(lanes.NoSuchLaneError):
        lanes.named(run, "system-learning")
    assert context.block(run)["lanes"] == [] and context.block(run)["mode"] == "project"


# ---- what it reads --------------------------------------------------------------------------------------------------

def test_it_reads_only_sessions_canopy_has_closed(w):
    still = _chat(w, w["alice"], "going on", project=w["one"], closed=False)
    target = aim(w["general-learning"], w["ws"], w["one"])
    assert targets.start(target) == (None, targets.NOTHING_NEW)
    Session.objects.filter(pk=still.session_id).update(status=Session.ARCHIVED)
    assert _served(_start(target)) == {still.pk}


def test_each_session_is_asked_only_what_everyone_in_it_agreed_to(w):
    """Alice agreed to both, Bob only to project learning, Carol only to system learning. A conversation holds all a run
    read, so sessions agreed to differently are never in one run."""
    both = _chat(w, w["alice"], "both", project=w["one"])
    only_project = _chat(w, w["bob"], "project", project=w["one"])
    only_system = _chat(w, w["carol"], "system", project=w["one"])
    target = aim(w["general-learning"], w["ws"])
    aim(w["project-learning"], w["ws"], w["one"])
    p = f"project-learning:{w['one'].pk}"
    seen = {}
    for _ in range(3):
        run = _start(target)
        seen[tuple(_names(run))] = _served(run)
        _done(run)
    assert seen == {("system-learning", p): {both.pk}, (p,): {only_project.pk}, ("system-learning",): {only_system.pk}}
    assert targets.start(target) == (None, targets.NOTHING_NEW)             # each read once, by one run


def test_sessions_of_two_projects_are_not_read_together(w):
    a, b = _chat(w, w["alice"], "a", project=w["one"]), _chat(w, w["alice"], "b", project=w["two"])
    for p in ("one", "two"):
        aim(w["project-learning"], w["ws"], w[p])
    target = aim(w["general-learning"], w["ws"])
    first, = [_served(run) for run in [_start(target)]]
    _done(BrainRun.objects.get(target=target))
    assert first | _served(_start(target)) == {a.pk, b.pk} and len(first) == 1


def test_aimed_at_one_project_it_files_for_no_other(w):
    src = _chat(w, w["alice"], "both", project=w["one"])
    associate.put(src, w["two"], how="declared", tier="core")
    aim(w["project-learning"], w["ws"], w["two"])
    run = _start(aim(w["general-learning"], w["ws"], w["one"]))
    assert _names(run) == [f"project-learning:{w['one'].pk}"]               # and no system list is kept here yet
    aim(w["system-learning"], w["ws"])
    _done(run)
    again = _start(run.target)
    assert _names(again) == ["system-learning", f"project-learning:{w['one'].pk}"]


def test_a_project_without_learning_gets_no_findings(w):
    _chat(w, w["alice"], "both", project=w["one"])
    assert _names(_start(aim(w["general-learning"], w["ws"]))) == ["system-learning"]


def test_a_session_tied_to_a_project_later_is_read_again_for_it(w):
    src = _chat(w, w["alice"], "both")
    aim(w["project-learning"], w["ws"], w["one"])
    target = aim(w["general-learning"], w["ws"])
    run = _start(target)
    assert _names(run) == ["system-learning"] and _served(run) == {src.pk}
    _done(run)
    associate.put(src, w["one"], how="declared", tier="core")
    assert _served(_start(target)) == {src.pk}


def test_what_it_read_does_not_count_for_the_other_modes_nor_theirs_for_it(w):
    """So the same sessions can be read both ways and the findings compared."""
    src = _chat(w, w["alice"], "both", project=w["one"])
    general, project = aim(w["general-learning"], w["ws"], w["one"]), aim(w["project-learning"], w["ws"], w["one"])
    for target in (general, project):
        run = _start(target)
        assert _served(run) == {src.pk}
        _done(run)


def test_a_rule_against_the_general_learner_keeps_it_out(w):
    _chat(w, w["alice"], "both", project=w["one"])
    LearningConsent.objects.filter(user=w["alice"]).update(standing_rules=[{"capability": "general-learning"}])
    assert targets.start(aim(w["general-learning"], w["ws"], w["one"])) == (None, targets.NOTHING_NEW)
    assert targets.start(aim(w["project-learning"], w["ws"], w["one"]))[0] is not None


def test_a_learner_switched_off_is_asked_nothing(w):
    _chat(w, w["alice"], "both", project=w["one"])
    registry.update(w["project-learning"], enabled=False)
    assert targets.start(aim(w["general-learning"], w["ws"], w["one"])) == (None, targets.NOTHING_NEW)


# ---- what it files --------------------------------------------------------------------------------------------------

@pytest.fixture()
def reading_both(w):
    aim(w["system-learning"], w["ws"])
    w["src"] = _chat(w, w["alice"], "both", project=w["one"])
    w["target"] = aim(w["general-learning"], w["ws"], w["one"])
    w["run"] = _start(w["target"])
    w["page"] = read_page(w["run"])
    w["p"] = f"project-learning:{w['one'].pk}"
    return w


def test_a_finding_is_filed_under_the_learner_whose_question_it_answers(reading_both):
    w = reading_both
    idea, finding = _finding(w["run"], w["p"], w["src"]), _finding(w["run"], "system-learning", w["src"])
    assert (idea.capability.slug, idea.subject_type, idea.subject) == ("project-learning", "project", str(w["one"].pk))
    assert (finding.capability.slug, finding.subject_type, finding.subject) == ("system-learning", "system", "acme")
    assert {idea.run_id, finding.run_id} == {w["run"].pk}
    # who reads each is that learner's rule: carol, a member, reads her workspace's project and not the system's list
    readable = set(outputs.visible_to(w["carol"]).values_list("pk", flat=True))
    assert idea.pk in readable and finding.pk not in readable


def test_a_finding_must_say_whose_it_is_and_be_of_that_kind(reading_both):
    w = reading_both
    for wrong in ("", "project-learning", f"project-learning:{w['two'].pk}"):
        with pytest.raises(lanes.NoSuchLaneError, match="system-learning"):
            lanes.named(w["run"], wrong)
    with pytest.raises(emit.EmitRefusedError, match="emits finding"):
        emit.emit(lanes.named(w["run"], "system-learning"), kind="idea", title="t", body={}, source_ids=[w["src"].pk])


def test_the_same_words_in_two_lanes_are_two_findings_and_twice_in_one_is_one(reading_both):
    w = reading_both
    registry.update(w["project-learning"], output_kinds=["finding", "idea"])
    w["run"].refresh_from_db()
    made = [emit.emit(lanes.named(w["run"], lane), kind="finding", title="t", body={"what": "x"}, source_ids=[w["src"].pk]).pk
            for lane in ("system-learning", w["p"], w["p"])]
    assert made[0] != made[1] == made[2]


def test_a_repeat_folds_into_what_the_old_mode_found_and_the_other_way_round(reading_both):
    w = reading_both
    first = _finding(w["run"], w["p"], w["src"], key="a:b")
    old = _start(aim(w["project-learning"], w["ws"], w["one"]))
    read_page(old)
    again = emit.emit(old, kind="idea", title="Same", body={"what": "x"}, source_ids=[w["src"].pk], key="a:b")
    assert again.pk == first.pk and again.folded
    _done(w["run"])
    other = _chat(w, w["alice"], "more", project=w["one"])
    nxt = _start(w["target"])
    read_page(nxt)
    told = context.block(nxt)
    assert [(f["id"], f["lane"]) for f in told["open_findings"]] == [(first.pk, w["p"])]
    assert _finding(nxt, w["p"], other, key="a:b").pk == first.pk


def test_the_run_is_told_its_lanes_and_what_each_session_touched(reading_both):
    w = reading_both
    doc = context.document(w["run"])
    assert doc["mode"] == "general" and [x["lane"] for x in doc["lanes"]] == ["system-learning", w["p"]]
    assert doc["lanes"][1]["name"] == "One" and "idea" in doc["lanes"][1]["output_kinds"]
    words = "\n".join(context.prompt_lines(w["run"], doc=doc))
    assert f"lane `{w['p']}`" in words and "Every brain_emit names its `lane`" in words
    touched = {t["object"] for t in w["page"]["sources"][0]["touched"]}
    assert touched == {"agent:ada", f"project:{w['one'].pk}"}


def test_the_lanes_of_an_output_already_made_are_found_by_its_id(reading_both):
    w = reading_both
    idea = _finding(w["run"], w["p"], w["src"])
    assert lanes.name(lanes.holding(w["run"], idea.pk)) == w["p"] and lanes.holding(w["run"], 10**9) is w["run"]


# ---- a removal reaches it --------------------------------------------------------------------------------------------

def test_dropping_one_class_takes_back_that_lane_s_findings_and_the_run_s_conversation(reading_both):
    w = reading_both
    idea, finding = _finding(w["run"], w["p"], w["src"]), _finding(w["run"], "system-learning", w["src"])
    art = lineage.record(w["run"], "link", "https://example.org/x")
    _done(w["run"])
    agree(w["alice"], "system")                                             # project learning no more
    done = cascade.sweep()
    idea.refresh_from_db(), finding.refresh_from_db(), art.refresh_from_db()
    assert (idea.state, finding.state) == (BrainOutput.WITHDRAWN, BrainOutput.ACTIVE)
    assert art.state != BrainRunArtifact.LIVE and done["runs"] == 1


def test_stopping_the_general_learner_reaches_what_it_found_for_others(reading_both):
    w = reading_both
    idea = _finding(w["run"], w["p"], w["src"])
    assert OutputLineage.objects.get(output_kind="brain.output", output_id=str(idea.pk)).learners == [
        ["general-learning", "general"]]
    _done(w["run"])
    cascade.sweep()
    idea.refresh_from_db()
    assert idea.state == BrainOutput.ACTIVE
    LearningConsent.objects.filter(user=w["alice"]).update(standing_rules=[{"capability": "general-learning"}])
    assert cascade.sweep()["runs"] == 1
    idea.refresh_from_db()
    assert idea.state == BrainOutput.WITHDRAWN


def test_what_a_removal_asked_for_again_is_read_at_the_schedule_and_then_done(reading_both):
    w = reading_both
    _done(w["run"])
    more = [_chat(w, who, t, project=w["one"]) for who, t in ((w["alice"], "x"), (w["alice"], "y"))]
    run = _start(w["target"])
    assert _served(run) == {m.pk for m in more}
    idea = _finding(run, w["p"], more[0])
    _done(run)
    consent.exclude(w["alice"], more[0])
    cascade.sweep()
    idea.refresh_from_db()
    assert idea.state == BrainOutput.STALE
    assert targets.start_finished() == 0                                    # not at once, over and over
    again = _start(w["target"])
    assert _served(again) == {more[1].pk}
    _done(again)
    assert targets.start(w["target"]) == (None, targets.NOTHING_NEW)


def test_consent_withdrawn_while_it_runs_stops_the_emit(reading_both):
    w = reading_both
    consent.revoke(w["alice"])
    with pytest.raises(emit.EmitRefusedError, match="no longer open"):
        _finding(w["run"], w["p"], w["src"])


# ---- nobody reaches further through it ---------------------------------------------------------------------------------

def _below(w, role):
    """A workspace under the world's, with a project in it, where alice has `role`; the system learner reads the top."""
    ws = Workspace.objects.create(slug="acme-team", display_name="Team", parent=w["ws"], created_by=w["owner"])
    reads(ws)
    member(w["alice"], ws, role)
    aim(w["system-learning"], w["ws"])
    w["three"] = AgentProject.objects.create(agent=w["operator"], ext_id="three", name="Three", handle="three", workspace=ws,
                                             status=AgentProject.ACTIVE)
    return ws


def test_a_run_files_in_a_list_above_only_for_someone_who_manages_learning_there(w):
    below = _below(w, WorkspaceMembership.OWNER)
    p = f"project-learning:{w['three'].pk}"
    s = Session.objects.create(workspace=below, created_by=w["alice"], agent=w["operator"], title="t", status=Session.ARCHIVED)
    said(s, w["alice"])
    associate.put(sources.for_session(s), w["three"], how="declared", tier="core")
    target = aim(w["general-learning"], below, w["three"], by=w["alice"])       # she manages the team, not what is above it
    assert _names(_done(_start(target))) == [p]
    probe = targets._probe(aim(w["general-learning"], below, by=w["alice"]))    # nor does a whole workspace get a second list
    assert "system-learning" not in _names(probe)
    target.created_by = target.created_for = w["owner"]
    target.save()
    assert [lanes.name(x) for x in lanes.possible(targets._probe(target))] == ["system-learning", p]
    WorkspaceMembership.objects.filter(user=w["owner"]).update(role=WorkspaceMembership.EDITOR)     # asked again each time
    target = type(target).objects.get(pk=target.pk)
    assert [lanes.name(x) for x in lanes.possible(targets._probe(target))] == [p]


def test_a_target_an_agent_aimed_reaches_no_further_than_the_person_it_did_it_for(w):
    below = _below(w, WorkspaceMembership.OWNER)
    p = f"project-learning:{w['three'].pk}"
    login = w["operator"].user                                                  # an admin's login, asked by alice
    WorkspaceMembership.objects.filter(user=login, workspace=w["ws"]).update(role=WorkspaceMembership.ADMIN)

    def files(target):
        return [lanes.name(x) for x in lanes.possible(targets._probe(type(target).objects.get(pk=target.pk)))]

    target = aim(w["general-learning"], below, w["three"], by=login, answers=w["alice"])
    assert target.created_for == w["alice"] and files(target) == [p]
    type(target).objects.update(created_for=w["owner"])
    assert files(target) == ["system-learning", p]
    type(w["owner"]).objects.filter(pk=w["owner"].pk).update(is_active=False)
    assert files(target) == [p]
    type(target).objects.update(created_for=None)                               # nobody answers for it
    assert files(target) == [p]


def test_losing_the_role_closes_the_lane_of_a_run_under_way(reading_both):
    w = reading_both
    type(w["target"]).objects.update(created_by=w["owner"], created_for=w["owner"])
    run = BrainRun.objects.get(pk=w["run"].pk)
    assert [x["lane"] for x in context.block(run)["lanes"]] == ["system-learning", w["p"]]
    made = _finding(run, "system-learning", w["src"])
    WorkspaceMembership.objects.filter(user=w["owner"]).update(role=WorkspaceMembership.EDITOR)
    run = BrainRun.objects.get(pk=run.pk)
    assert [x["lane"] for x in context.block(run)["lanes"]] == [w["p"]] and lanes.holding(run, made.pk) is run
    with pytest.raises(lanes.NoSuchLaneError):
        lanes.named(run, "system-learning")
    assert _finding(run, w["p"], w["src"]).state == BrainOutput.ACTIVE
    assert api_run._for_places(run) is run                                      # nor are places looked for beyond its own


def test_a_run_is_told_only_what_everyone_who_reads_its_lanes_reads(w):
    """Of the workspace's own list only when that is all it files for; of a project that keeps its learning to its
    people only when it files for nothing else."""
    for slug in ("project-learning", "system-learning"):
        aim(w[slug], w["ws"], w["one"] if slug == "project-learning" else None)
    aim(w["project-learning"], w["ws"], w["two"])
    src = _chat(w, w["alice"], "both", project=w["one"])
    associate.put(src, w["two"], how="declared", tier="core")
    target = aim(w["general-learning"], w["ws"])
    run = _start(target)
    read_page(run)
    one, two = (f"project-learning:{w[n].pk}" for n in ("one", "two"))
    made = {x: _finding(run, x, src, key=f"k:{x[:3]}", title=x) for x in ("system-learning", one, two)}
    assert _told(run) == {made[one].pk, made[two].pk}
    AgentProject.objects.filter(pk=w["two"].pk).update(learning_people_only=True)
    assert _told(run) == {made[one].pk}
    only = BrainRun.objects.get(pk=run.pk)
    only.lanes = [x for x in only.lanes if x["subject"] == str(w["two"].pk)]
    assert _told(only) == {made[two].pk}


def test_a_run_s_agent_files_only_for_learners_it_operates(w):
    aim(w["system-learning"], w["ws"])
    target = aim(w["general-learning"], w["ws"], w["one"])
    other = Agent.objects.create(slug="eve", name="Eve", owner=w["owner"], workspace=w["ws"], user=user("eve_login"))
    registry.update(w["system-learning"], operators=[other], by=w["root"])
    assert [lanes.name(x) for x in lanes.possible(targets._probe(target))] == [f"project-learning:{w['one'].pk}"]


def _told(run):
    b = context.block(run)
    return {f["id"] for k in ("open_findings", "dismissed_findings", "others_findings", "predictions_due") for f in b[k]}


def test_a_run_is_told_only_of_what_rests_on_sessions_all_its_lanes_may_read(w):
    """Bob agreed to project learning and not system learning: a finding from his session is not put beside a system
    question, nor Carol's the other way round."""
    made = {}
    for slug, who, project in (("project-learning", "bob", w["one"]), ("system-learning", "carol", None)):
        src = _chat(w, w[who], f"{who} says", project=project)
        old = _start(aim(w[slug], w["ws"], project))
        read_page(old)
        kind = "idea" if project else "finding"
        made[who] = [emit.emit(old, kind=kind, title=f"{who} {n}", body={"what": n}, source_ids=[src.pk], key=f"k:{n}")
                     for n in ("open", "gone")]
        BrainOutput.objects.filter(pk=made[who][1].pk).update(status="dismissed", status_at=timezone.now())
        _done(old)
    target = aim(w["general-learning"], w["ws"], w["one"])
    _chat(w, w["alice"], "both", project=w["one"])
    run = _start(target)
    if len(_names(run)) == 1:                                                    # Bob's own session, read by a run of its own
        read_page(run)
        _done(run)
        run = _start(target)
    assert len(_names(run)) == 2 and _told(run) == set()
    words = "\n".join(context.prompt_lines(run))
    assert "bob" not in words and "carol" not in words
    block = context.block(run)
    assert (block["open_findings_total"], block["dismissed_findings_total"]) == (0, 0)
    agree(w["bob"], "project", "system")                                         # now he agreed to both
    assert _told(run) == {o.pk for o in made["bob"]}


def test_a_rule_against_the_general_learner_covers_what_it_is_told(w):
    src = _chat(w, w["bob"], "his", project=w["one"])
    old = _start(aim(w["project-learning"], w["ws"], w["one"]))
    read_page(old)
    found = emit.emit(old, kind="idea", title="t", body={"what": "x"}, source_ids=[src.pk], key="a:b")
    _done(old)
    target = aim(w["general-learning"], w["ws"], w["one"])
    _chat(w, w["alice"], "both", project=w["one"])
    run = _start(target)
    assert _names(run) == [f"project-learning:{w['one'].pk}"]
    assert _told(run) == {found.pk}
    LearningConsent.objects.filter(user=w["bob"]).update(standing_rules=[{"capability": "general-learning"}])
    assert _told(run) == set()


def test_a_rule_reaches_a_reader_with_no_purposes_and_the_page_that_explains_it(w):
    src = _chat(w, w["alice"], "both", project=w["one"])
    run = _start(aim(w["general-learning"], w["ws"], w["one"]))
    lane = lanes.named(run, f"project-learning:{w['one'].pk}")
    BrainCapability.objects.filter(pk=w["general-learning"].pk).update(purposes=[])
    url = f"/api/w/acme/brain/why/{src.session_id}?learner=general-learning"
    client = Client()
    client.force_login(w["alice"])
    assert reading.eligible_for(lane).exists() and client.get(url).json()["eligible"]
    LearningConsent.objects.filter(user=w["alice"]).update(standing_rules=[{"capability": "general-learning"}])
    assert not reading.eligible_for(lane).exists()
    got = client.get(url).json()
    assert not got["eligible"] and got["reason"].startswith("standing_rule")


def test_what_a_lane_made_keeps_the_purpose_it_was_made_for(reading_both):
    w = reading_both
    idea = _finding(w["run"], w["p"], w["src"])
    was = lanes.named(w["run"], w["p"]).purpose
    registry.update(w["project-learning"], purposes=["another", was])
    assert lanes.purpose_of(BrainOutput.objects.get(pk=idea.pk)) == was


# ---- starting as sessions finish -------------------------------------------------------------------------------------

def test_a_run_starts_once_a_session_is_finished_and_one_at_a_time(w):
    target = aim(w["general-learning"], w["ws"], w["one"])
    aim(w["project-learning"], w["ws"], w["one"])
    assert target.max_runs_per_day == 24 and targets.start_finished() == 0
    _chat(w, w["alice"], "both", project=w["one"])
    assert targets.start_finished() == 1 and targets.start_finished() == 0   # open still; the old learners are the clock's
    run = BrainRun.objects.get()
    assert run.target_id == target.pk
    read_page(run)
    _done(run)
    assert targets.start_finished() == 0                                    # nothing new
    _chat(w, w["alice"], "next", project=w["one"])
    assert targets.start_finished() == 1


@pytest.mark.parametrize("how", ["failed", "read nothing", "paused", "off"])
def test_it_waits_for_its_schedule_after_a_fault_or_when_stopped(w, how):
    target = aim(w["general-learning"], w["ws"], w["one"])
    _chat(w, w["alice"], "both", project=w["one"])
    if how in ("failed", "read nothing"):
        runs.finish(_start(target), ok=how != "failed")
    elif how == "paused":
        AgentSchedule.objects.filter(pk=target.schedule_id).update(paused_until=timezone.now() + dt.timedelta(days=1))
    else:
        AgentSchedule.objects.filter(pk=target.schedule_id).update(enabled=False)
    assert targets.start_finished() == 0


def test_eligible_for_a_run_with_no_lanes_is_nothing(w):
    _chat(w, w["alice"], "both", project=w["one"])
    bare = BrainRun(capability=w["general-learning"], subject_type="project", subject=str(w["one"].pk), purpose="general",
                    scope="acme")
    assert not reading.eligible_for(bare).exists()
