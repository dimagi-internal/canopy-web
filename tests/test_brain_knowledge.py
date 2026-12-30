"""The knowledge graph: Brain's outputs and canopy's project records as typed, bitemporal facts with provenance, read
only by the rule of the evidence each rests on, and gone when that evidence goes.

dimagi → connect. jj owns dimagi and the agent ada; alice is a member of connect only; pat is a member of dimagi who
is no admin. A system finding is jj's to read (an owner, as himself); alice and pat see nothing of it."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.agents.models import Agent, AgentProject
from apps.brain import findings, registry
from apps.brain.knowledge import project as kp
from apps.brain.knowledge import vocabulary as v
from apps.brain.knowledge.store import Ref
from apps.brain.models import BrainCapability, BrainOutput, KnowledgeAssertion, KnowledgeEntity
from apps.workspaces.models import Workspace
from apps.workspaces.models import WorkspaceMembership as M
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.brain_world import member, user
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

TITLE = "Version bumps collide when two canopy PRs merge"


@built_once
def w():
    registry.ensure_builtin()
    jj, alice, pat = user("jj"), user("alice"), user("pat")
    dimagi = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj, parent=dimagi)
    member(jj, dimagi, M.OWNER)
    member(pat, dimagi)
    member(alice, connect)
    ada = Agent.objects.create(slug="ada", name="Ada", owner=jj, workspace=dimagi)
    registry.ensure_learners()
    system = BrainCapability.objects.get(slug="system-learning")
    return {"jj": jj, "alice": alice, "pat": pat, "dimagi": dimagi, "connect": connect, "ada": ada, "system": system}


def _finding(w, title=TITLE, **kw):
    body = {"type": "friction", "fix_belongs": {"repo": "dimagi-internal/Canopy.git", "agent": "ada", "skill": "x"}}
    return BrainOutput.objects.create(capability=w["system"], kind="finding", workspace=w["dimagi"],
                                      subject_type="system", subject="dimagi", title=title,
                                      body={**body, **kw.pop("body", {})}, **kw)


def _about(client, entity, **params):
    return client.get("/api/w/dimagi/brain/knowledge/about", {"entity": entity, **params})


def _preds(data) -> set:
    return {f["predicate"] for f in data["facts"]}


def test_a_finding_becomes_typed_facts_that_carry_no_words(w):
    out = _finding(w)
    kp.sync()
    me = KnowledgeEntity.objects.get(type=v.PROBLEM, key=f"output:{out.pk}")
    assert me.name == ""                                    # its words are the output's, never copied
    facts = KnowledgeAssertion.objects.filter(subject=me, superseded_at__isnull=True)
    assert {f.predicate for f in facts} == {"observed_in", "status", "issue_type", "affects", "belongs_to"}
    assert KnowledgeEntity.objects.get(type=v.REPO).key == "canopy"
    assert TITLE not in str(list(KnowledgeAssertion.objects.values()))


def test_the_owner_reads_it_by_the_outputs_rule_and_others_see_nothing(w):
    out = _finding(w)
    kp.sync()
    r = _about(_client(w["jj"]), "agent:ada")
    assert r.status_code == 200, r.content
    data = r.json()
    assert "affects" in _preds(data)
    problem = next(e for e in data["entities"] if e["type"] == v.PROBLEM)
    assert problem["name"] == TITLE                         # named through the output he may read
    assert any(e == {"kind": "output", "ref": str(out.pk)} for f in data["facts"] for e in f["evidence"])
    for who in ("pat", "alice"):                            # a plain member; a member of the sub-workspace only
        assert _about(_client(w[who]), "agent:ada").status_code == 404
    assert _client(w["pat"]).get("/api/w/dimagi/brain/knowledge/counts").json()["facts"] == 0
    assert _client(w["alice"]).get("/api/w/connect/brain/knowledge/counts").json()["facts"] == 0


def test_a_withdrawn_output_takes_its_facts_with_it_at_once(w):
    out = _finding(w)
    kp.sync()
    BrainOutput.objects.filter(pk=out.pk).update(state=BrainOutput.WITHDRAWN, title="", body={})
    assert _about(_client(w["jj"]), "repo:canopy").status_code == 404      # before any sync: read by the output's rule
    kp.sync()
    assert set(KnowledgeAssertion.objects.filter(origin=f"output:{out.pk}", superseded_at__isnull=True)
               .values_list("state", flat=True)) == {KnowledgeAssertion.WITHDRAWN}


def test_status_is_bitemporal_and_a_decision_verifies_it(w, django_capture_on_commit_callbacks):
    t0 = timezone.now() - dt.timedelta(days=10)
    out = _finding(w)
    BrainOutput.objects.filter(pk=out.pk).update(created_at=t0)
    kp.sync()
    with django_capture_on_commit_callbacks(execute=True):
        findings.set_status(BrainOutput.objects.get(pk=out.pk), "accepted", by=w["jj"])
    with django_capture_on_commit_callbacks(execute=True):
        findings.set_status(BrainOutput.objects.get(pk=out.pk), "done", by=w["jj"],
                            refs=[{"kind": "pr", "url": "https://github.com/dimagi-internal/canopy/pull/1"}])
    c = _client(w["jj"])
    now = _about(c, f"problem:output:{out.pk}", predicate="status,fixed_by").json()
    assert {(f["predicate"], f["value"].get("status")) for f in now["facts"]} == {("status", "done"),
                                                                                  ("fixed_by", None)}
    assert {f["verification"] for f in now["facts"]} == {"confirmed"}
    then = _about(c, f"problem:output:{out.pk}", predicate="status",
                  as_of=(t0 + dt.timedelta(days=1)).isoformat()).json()
    assert [f["value"]["status"] for f in then["facts"]] == ["open"]     # what was true then, as canopy knows now
    before = _about(c, f"problem:output:{out.pk}", predicate="status",
                    known_at=(t0 + dt.timedelta(days=1)).isoformat()).json()
    assert before["facts"] == []                                          # canopy had not learned it yet
    history = KnowledgeAssertion.objects.filter(subject__key=f"output:{out.pk}", predicate="status")
    assert {f.value["status"] for f in history} >= {"open", "accepted", "done"}   # nothing overwritten


def test_a_merged_finding_is_one_thing(w, django_capture_on_commit_callbacks):
    keep, dup = _finding(w), _finding(w, title="the same, said again")
    kp.sync()
    with django_capture_on_commit_callbacks(execute=True):
        findings.merge(keep, dup, by=w["jj"])
    data = _about(_client(w["jj"]), f"problem:output:{dup.pk}").json()
    assert data["entity"]["key"] == f"output:{keep.pk}"
    assert not KnowledgeAssertion.objects.filter(origin=f"output:{dup.pk}", superseded_at__isnull=True).exists()


def test_a_project_record_is_read_by_the_project_rule(w):
    p = AgentProject.objects.create(workspace=w["dimagi"], handle="kc", name="Kangaroo", agent=w["ada"], ext_id="P1",
                                    owner_user=w["jj"], visibility=AgentProject.PERSONAL)
    p.member_agents.add(w["ada"])
    kp.sync()
    data = _about(_client(w["jj"]), "agent:ada", predicate="works_on").json()
    assert [e["name"] for e in data["entities"] if e["type"] == v.PROJECT] == ["Kangaroo"]
    assert _about(_client(w["pat"]), "agent:ada").status_code == 404   # a personal project is its readers' alone


def test_a_second_sync_writes_nothing(w):
    _finding(w)
    kp.sync()
    assert kp.sync()["written"] == 0


def test_search_finds_a_problem_by_its_finding_s_title_for_its_reader_only(w):
    _finding(w)
    kp.sync()
    got = _client(w["jj"]).get("/api/w/dimagi/brain/knowledge/search", {"q": "version bumps"}).json()
    assert [e["name"] for e in got["entities"]] == [TITLE]
    assert _client(w["pat"]).get("/api/w/dimagi/brain/knowledge/search", {"q": "version"}).json()["entities"] == []


def test_the_vocabulary_refuses_a_fact_it_does_not_hold(w):
    with pytest.raises(ValueError):
        kp.STORE.reconcile("dimagi", v.CANOPY, "test:1", [kp.Desired(
            Ref(v.REPO, "canopy"), "affects", object=Ref(v.AGENT, "ada"), valid_from=timezone.now(),
            evidence=(kp.Evidence("workspace", "dimagi"),))], now=timezone.now())


# ---- phase 2: what learners state, what agents took up -------------------------------

def test_a_learner_states_what_its_finding_touches_and_never_a_person(w):
    from apps.brain.knowledge.project import check_stated

    check_stated({"facts": [{"predicate": "affects", "object": "agent:ada"},
                            {"predicate": "belongs_to", "object": "repo:dimagi-internal/hal"}]}, workspaces={"dimagi"})
    for bad in ({"predicate": "about", "object": f"person:{w['jj'].pk}"},
                {"predicate": "affects", "object": "agent:nobody"},
                {"predicate": "status", "object": "repo:x"},
                {"predicate": "affects", "object": "repo:x"}):
        with pytest.raises(ValueError):
            check_stated({"facts": [bad]}, workspaces={"dimagi"})
    out = _finding(w, body={"facts": [{"predicate": "belongs_to", "object": "repo:hal"}]})
    kp.sync()
    repos = set(KnowledgeAssertion.objects.filter(origin=f"output:{out.pk}", predicate="belongs_to",
                                                  superseded_at__isnull=True).values_list("object__key", flat=True))
    assert repos == {"canopy", "hal"}


def test_an_agent_s_lesson_is_its_own_and_its_owner_s(w):
    out = _finding(w)
    kp.sync()
    assert kp.learned(w["ada"], out)[1] is True
    assert kp.learned(w["ada"], out)[1] is False                # once
    fact = KnowledgeAssertion.objects.get(predicate="learned", superseded_at__isnull=True)
    assert fact.namespace == "agent:ada"
    assert "learned" in _preds(_about(_client(w["jj"]), "agent:ada").json())       # its owner
    kp.learned(w["ada"], out, taken=False)
    assert "learned" not in _preds(_about(_client(w["jj"]), "agent:ada").json())
    r = _client(w["jj"]).post("/api/w/dimagi/brain/knowledge/learned", {"output": out.pk},
                              content_type="application/json")
    assert r.status_code == 403                                 # a person records no agent's lesson for it


def test_a_random_audits_label_confirms_and_refutes_nothing(w):
    from apps.brain.models import BrainAudit

    out = _finding(w, status="accepted")
    BrainAudit.objects.create(capability=w["system"], workspace=w["dimagi"], kind=BrainAudit.FINDING, output=out,
                              labeller=w["jj"], week=timezone.now().date(), frame=1, drawn=1,
                              verdict=BrainAudit.WRONG, labelled_at=timezone.now())
    kp.sync()
    assert set(KnowledgeAssertion.objects.filter(origin=f"output:{out.pk}", superseded_at__isnull=True)
               .values_list("verification", flat=True)) == {"confirmed"}      # the decision's


def test_facts_carry_their_basis_and_a_citation(w):
    out = _finding(w, status="accepted", status_at=timezone.now())
    p = AgentProject.objects.create(workspace=w["dimagi"], handle="kc", name="Kangaroo", agent=w["ada"], ext_id="P1",
                                    owner_user=w["jj"], visibility=AgentProject.WORKSPACE)
    p.member_agents.add(w["ada"])
    kp.sync()
    rows = KnowledgeAssertion.objects.filter(superseded_at__isnull=True)
    basis = {(r.origin.split(":")[0], r.predicate): r.basis for r in rows}
    assert basis[("output", "affects")] == "inferred"          # a learner concluded it
    assert basis[("output", "status")] == "attested"           # a person decided it
    assert basis[("project", "works_on")] == "attested"        # a record says it
    data = _about(_client(w["jj"]), f"problem:output:{out.pk}").json()
    assert all(f["cite"] == f"fact:{f['id']}" for f in data["facts"])
    kp.learned(w["ada"], out)
    assert KnowledgeAssertion.objects.get(predicate="learned", superseded_at__isnull=True).basis == "declared"


def _hcp(w, who, project, **kw):
    from apps.contacts.models import Person, PersonFact

    person = Person.objects.filter(user=w[who]).first() or Person.objects.create(user=w[who])
    return PersonFact.objects.create(person=person, kind="project", statement="I lead this", project=project, **kw)


def test_a_person_s_own_hcp_entry_joins_the_graph_for_them_alone(w):
    p = AgentProject.objects.create(workspace=w["dimagi"], handle="kc", name="Kangaroo", agent=w["ada"], ext_id="P1",
                                    owner_user=w["jj"], visibility=AgentProject.WORKSPACE)
    entry = _hcp(w, "pat", p)
    kp.sync()
    fact = KnowledgeAssertion.objects.get(origin=f"hcp:{entry.entry_id}", superseded_at__isnull=True)
    assert (fact.predicate, fact.basis) == ("works_on", "declared")
    assert "I lead this" not in str(list(KnowledgeAssertion.objects.values()))     # its words stay in HCP
    assert "works_on" in _preds(_about(_client(w["pat"]), f"project:{p.pk}").json())   # pat, about pat
    owner = _about(_client(w["jj"]), f"project:{p.pk}").json()                     # the owner reads the project...
    assert not any(e["kind"] == "hcp_entry" for f in owner["facts"] for e in f["evidence"])  # ...not pat's entry
    entry.retracted_at = timezone.now()                                             # gone at once, before a sync
    entry.save(update_fields=["retracted_at"])
    after = _about(_client(w["pat"]), f"project:{p.pk}").json()                   # the project's record, no entry
    assert not any(e["kind"] == "hcp_entry" for f in after["facts"] for e in f["evidence"])
    kp.sync()
    assert not KnowledgeAssertion.objects.filter(origin=f"hcp:{entry.entry_id}", superseded_at__isnull=True).exists()


def test_a_personal_project_entry_or_a_contradicted_one_is_not_joined(w):
    mine = AgentProject.objects.create(workspace=w["dimagi"], handle="me", name="Mine", agent=w["ada"], ext_id="P2",
                                       owner_user=w["pat"], visibility=AgentProject.PERSONAL)
    shared = AgentProject.objects.create(workspace=w["dimagi"], handle="kc", name="Kangaroo", agent=w["ada"],
                                         ext_id="P1", owner_user=w["jj"], visibility=AgentProject.WORKSPACE)
    _hcp(w, "pat", mine)
    _hcp(w, "pat", shared, status="conflicted")
    kp.sync()
    assert not KnowledgeAssertion.objects.filter(origin__startswith="hcp:").exists()


def test_consolidation_proposes_a_duplicate_and_accepting_merges_it(w):
    from apps.brain.knowledge import consolidate
    from apps.brain.models import KnowledgeProposal

    old = _finding(w, title="Version bumps collide when two canopy PRs merge", key="a")
    new = _finding(w, title="Two canopy PRs merging collide on version bumps", key="b")
    _finding(w, title="Runner credentials expire overnight", key="c")
    kp.sync()
    assert consolidate.run() == {"merge": 1, "contradiction": 0, "withdrawn": 0}
    assert consolidate.run() == {"merge": 0, "contradiction": 0, "withdrawn": 0}       # once
    prop = KnowledgeProposal.objects.get()
    assert TITLE not in str(prop.reason) and prop.reason["what"] == "same_problem"
    listed = _client(w["pat"]).get("/api/w/dimagi/brain/knowledge/proposals").json()["proposals"]
    assert listed == []                                                 # not pat's to see
    jj = _client(w["jj"])
    [shown] = jj.get("/api/w/dimagi/brain/knowledge/proposals").json()["proposals"]
    assert shown["subject"]["name"] == new.title
    r = jj.post(f"/api/w/dimagi/brain/knowledge/proposals/{prop.pk}", {"decision": "accept"},
                content_type="application/json")
    assert r.status_code == 200, r.content
    new.refresh_from_db()
    assert (new.status, new.merged_into_id) == ("duplicate", old.pk)
    again = jj.post(f"/api/w/dimagi/brain/knowledge/proposals/{prop.pk}", {"decision": "reject"},
                    content_type="application/json")
    assert again.status_code in (404, 409)


def _cites(out, began):
    from apps.brain.models import BrainSource, OutputLineage
    from apps.canopy_sessions.models import Session

    sess = Session.objects.create(workspace=out.workspace, title="s")
    Session.objects.filter(pk=sess.pk).update(created_at=began)
    src = BrainSource.objects.create(ref=str(sess.pk), session=sess, workspace=out.workspace)
    OutputLineage.objects.create(output_id=str(out.pk), source=src)


def test_a_fix_that_did_not_hold_is_a_contradiction_to_decide(w):
    from apps.brain.knowledge import consolidate
    from apps.brain.models import KnowledgeProposal

    fixed_at = timezone.now() - dt.timedelta(days=5)
    root = _finding(w, key="a", status="done", status_at=fixed_at)
    before = _finding(w, key="b", title="Seen in a session that began before the fix", recurs_of=root)
    _cites(before, fixed_at - dt.timedelta(hours=3))
    kp.sync()
    assert consolidate.run()["contradiction"] == 0                      # its last sighting, not its return
    again = _finding(w, key="c", title="It came back", recurs_of=root)
    _cites(again, fixed_at + dt.timedelta(days=2))
    kp.sync()
    assert consolidate.run()["contradiction"] == 1
    prop = KnowledgeProposal.objects.get(kind="contradiction")
    assert prop.reason["what"] == "fix_did_not_hold"
    r = _client(w["jj"]).post(f"/api/w/dimagi/brain/knowledge/proposals/{prop.pk}", {"decision": "accept"},
                              content_type="application/json")
    assert r.status_code == 200, r.content
    root.refresh_from_db()
    assert root.status == "accepted"                                    # to be worked again
    health = _client(w["jj"]).get("/api/w/dimagi/brain/knowledge/health").json()
    assert health["proposals_decided"] == {"accepted": 1}
    assert health["by_origin"]["output"] > 0 and 0 <= health["unverified_share"] <= 1


def test_a_lesson_is_taken_back_after_its_finding_was_merged(w):
    from apps.brain import findings

    first, other = _finding(w), _finding(w, title="The same thing, seen again")
    kp.learned(w["ada"], first)
    findings.merge(other, first, by=w["jj"])
    first.refresh_from_db()
    assert kp.learned(w["ada"], first) == (other, False)                     # known already, under the merged one
    assert kp.learned(w["ada"], first, taken=False)[1] is True
    assert not KnowledgeAssertion.objects.filter(predicate="learned", superseded_at__isnull=True).exists()
