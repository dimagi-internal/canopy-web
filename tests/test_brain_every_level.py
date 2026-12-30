"""Brain learns at each level, not only the workspace: a system learner aimed at one agent, a learner about one person
aimed at that person, and an agent's own unattended work learned from on its owner's consent.

dimagi → connect. jj owns dimagi and the agent ada; alice and bob are members of connect. A session nobody was in (ada's
scheduled turn) has no person to ask, so its agent's owner answers for it, exactly as a participant would. A session a
person was in still needs that person."""
from __future__ import annotations

import pytest

from apps.agents.models import Agent
from apps.brain import eligibility, reading, registry, runs, sources, targets
from apps.brain.models import BrainCapability, BrainRun, BrainTarget
from apps.canopy_sessions.models import Message, Session
from apps.workspaces.models import Workspace
from apps.workspaces.models import WorkspaceMembership as M
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.brain_world import agree, member, read_page, reads, said, user
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def w():
    registry.ensure_builtin()
    jj, ca, alice, bob = (user(n) for n in ("jj", "connect_admin", "alice", "bob"))
    dimagi = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj, parent=dimagi)
    member(jj, dimagi, M.OWNER)
    member(ca, connect, M.ADMIN)
    for u in (alice, bob):
        member(u, connect)
    reads(dimagi)
    ada = Agent.objects.create(slug="ada", name="Ada", owner=jj, workspace=dimagi)
    hal = Agent.objects.create(slug="hal", name="Hal", owner=jj, workspace=connect)
    registry.ensure_learners()
    system = BrainCapability.objects.get(slug="system-learning")
    registry.update(system, by=jj, enabled=True)
    coaching = BrainCapability.objects.get(slug="coaching")
    coaching.operators.set([ada])
    registry.update(coaching, by=jj, enabled=True, entry="/canopy:brain-learn")
    return {"jj": jj, "ca": ca, "alice": alice, "bob": bob, "dimagi": dimagi, "connect": connect, "ada": ada,
            "hal": hal, "system": BrainCapability.objects.get(pk=system.pk),
            "coaching": BrainCapability.objects.get(pk=coaching.pk)}


def _unattended(agent, ws):
    """An agent's own work: a session of it no person created or joined (its scheduled turn)."""
    s = Session.objects.create(workspace=ws, agent=agent, created_by=None, origin=Session.ORIGIN_RUNNER,
                               title=f"{agent.slug} on its own")
    return sources.for_session(s)


def _by(person, agent, ws):
    s = Session.objects.create(workspace=ws, agent=agent, created_by=person, origin=Session.ORIGIN_WEB,
                               title=f"{person.username} with {agent.slug}")
    return sources.for_session(s)


def _p(cap) -> str:
    return (cap.purposes or [""])[0]


def _listed(cap, **kw) -> set:
    return set(eligibility.eligible_sources(cap, (cap.purposes or [""])[0], **kw).values_list("pk", flat=True))


# ---- an agent's own work, on its owner's consent ----------------------------------------------------------

def test_an_agent_s_unattended_session_is_read_once_its_owner_agrees(w):
    src = _unattended(w["ada"], w["dimagi"])
    cap = w["system"]
    assert eligibility.eligible(src, cap, _p(cap)).reason == f"no_consent:{w['jj'].pk}"   # its owner is the one asked
    assert src.pk not in _listed(cap)
    agree(w["jj"], "system")
    assert eligibility.eligible(src, cap, _p(cap)).ok
    assert src.pk in _listed(cap)                     # the listing says what the judgement says


def test_the_owner_is_asked_as_a_participant_is_where_the_session_ran(w):
    """jj agreed only for dimagi itself: hal's work in connect is outside it; and an owner who is no member where the
    agent ran is not asked at all."""
    agree(w["jj"], "system", workspaces=["dimagi"], include_new=False)
    there = _unattended(w["hal"], w["connect"])
    cap = w["system"]
    assert not eligibility.eligible(there, cap, _p(cap)).ok
    assert there.pk not in _listed(cap)
    here = _unattended(w["ada"], w["dimagi"])
    assert eligibility.eligible(here, cap, _p(cap)).ok and here.pk in _listed(cap)


def test_someone_s_session_with_an_agent_still_needs_that_person(w):
    agree(w["jj"], "system")
    src = _by(w["alice"], w["ada"], w["connect"])
    cap = w["system"]
    assert not eligibility.eligible(src, cap, _p(cap)).ok
    assert src.pk not in _listed(cap)
    agree(w["alice"], "system")
    assert eligibility.eligible(src, cap, _p(cap)).ok and src.pk in _listed(cap)


def test_an_owner_s_consent_never_covers_a_learner_about_a_person(w):
    agree(w["jj"], "individual", "system")
    src = _unattended(w["ada"], w["dimagi"])
    assert not eligibility.eligible(src, w["coaching"], "coach", subject=w["jj"]).ok


# ---- a system learner aimed at one agent ------------------------------------------------------------------

def _add(u, ws, **body):
    return _client(u).post(f"/api/w/{ws}/brain/targets", body, content_type="application/json")


def test_an_agent_target_reads_only_that_agent_s_sessions(w):
    agree(w["jj"], "system")
    agree(w["alice"], "system")
    ada_own, hal_own = _unattended(w["ada"], w["dimagi"]), _unattended(w["hal"], w["connect"])
    with_ada = _by(w["alice"], w["ada"], w["connect"])
    r = _add(w["jj"], "dimagi", learner="system-learning", about_agent="ada")
    assert r.status_code == 200, r.content
    body = r.json()
    assert (body["about"], body["about_agent"], body["label"]) == ("agent", "ada", "dimagi, agent ada")
    t = BrainTarget.objects.get(pk=body["id"])
    run = runs.start(w["system"], subject=t.agent, scope=t.workspace_id, target=t, accountable=w["jj"])
    assert (run.subject_type, run.subject) == ("agent", str(w["ada"].pk))
    assert set(reading.eligible_for(run).values_list("pk", flat=True)) == {ada_own.pk, with_ada.pk}
    assert hal_own.pk not in set(reading.eligible_for(run).values_list("pk", flat=True))


def test_an_agent_target_and_the_workspace_target_run_side_by_side(w):
    agree(w["jj"], "system")
    said(_unattended(w["ada"], w["dimagi"]).session)
    whole = targets.add(w["system"], workspace=w["dimagi"], by=w["jj"])
    one = targets.add(w["system"], workspace=w["dimagi"], agent=w["ada"], by=w["jj"])
    a, _ = targets.start(whole, accountable=w["jj"])
    b, why = targets.start(one, accountable=w["jj"])
    assert a is not None and b is not None, why
    assert {a.subject_type, b.subject_type} == {"system", "agent"}


def test_what_one_of_them_read_is_not_read_again_by_the_other(w):
    """The same learner looks for the same things in both, so a session is read once, whichever came first."""
    agree(w["jj"], "system")
    whole = targets.add(w["system"], workspace=w["dimagi"], by=w["jj"])
    one = targets.add(w["system"], workspace=w["dimagi"], agent=w["ada"], by=w["jj"])
    for first, then in ((one, whole), (whole, one)):
        src = _unattended(w["ada"], w["dimagi"])
        Message.objects.create(session=src.session, role=Message.ASSISTANT, turn_index=1, plaintext="done")
        run, why = targets.start(first, accountable=w["jj"])
        assert run is not None, why
        assert [x["source"] for x in read_page(run)["sources"]] == [src.pk]
        runs.finish(run, ok=True)
        assert targets.has_new(then) is False


def test_a_session_the_other_one_read_meanwhile_is_refused_saying_so(w):
    """Two runs open at once: what one learns stops being due for the other, which is told it was read, not lost."""
    agree(w["jj"], "system")
    whole = targets.add(w["system"], workspace=w["dimagi"], by=w["jj"])
    one = targets.add(w["system"], workspace=w["dimagi"], agent=w["ada"], by=w["jj"])
    src = _unattended(w["ada"], w["dimagi"])
    Message.objects.create(session=src.session, role=Message.ASSISTANT, turn_index=1, plaintext="done")
    slow, _ = targets.start(whole, accountable=w["jj"])
    quick, _ = targets.start(one, accountable=w["jj"])
    read_page(quick)
    runs.finish(quick, ok=True)
    with pytest.raises(reading.NotDueError, match="another run of this learner has read it"):
        reading.read_next(slow, source=src.pk)


def test_a_read_for_another_workspace_does_not_count_here(w):
    """What a run finds is seen in its own workspace and above, so the one below still learns from its session."""
    agree(w["jj"], "system")
    above = targets.add(w["system"], workspace=w["dimagi"], by=w["jj"])
    below = targets.add(w["system"], workspace=w["connect"], by=w["jj"])
    src = _unattended(w["hal"], w["connect"])
    Message.objects.create(session=src.session, role=Message.ASSISTANT, turn_index=1, plaintext="done")
    run, why = targets.start(above, accountable=w["jj"])
    assert run is not None, why
    assert [x["source"] for x in read_page(run)["sources"]] == [src.pk]
    runs.finish(run, ok=True)
    assert targets.has_new(above) is False and targets.has_new(below) is True


def test_an_agent_target_is_for_a_system_learner_and_an_agent_there(w):
    assert _add(w["jj"], "dimagi", learner="coaching", about_agent="ada").status_code == 422
    assert _add(w["ca"], "connect", learner="system-learning", about_agent="ada").status_code == 422   # ada is above
    assert _add(w["ca"], "connect", learner="system-learning", about_agent="hal").status_code == 200


# ---- a learner about one person, aimed at that person -----------------------------------------------------

def test_a_person_aims_coaching_at_themselves_once_they_agree(w):
    refused = _add(w["alice"], "connect", learner="coaching", about_person="alice@dimagi.com")
    assert refused.status_code == 422                       # not agreed to individual learning yet
    agree(w["alice"], "individual")
    r = _add(w["alice"], "connect", learner="coaching", about_person="alice@dimagi.com")
    assert r.status_code == 200, r.content
    body = r.json()
    assert (body["about"], body["label"]) == ("person", "connect, one person")      # never their address
    assert "alice" not in body["label"]
    t = BrainTarget.objects.get(pk=body["id"])
    mine, theirs = _by(w["alice"], w["hal"], w["connect"]), _by(w["bob"], w["hal"], w["connect"])
    agree(w["bob"], "individual")
    run = runs.start(w["coaching"], subject=t.person, scope=t.workspace_id, target=t, accountable=w["alice"])
    assert (run.subject_type, run.subject) == ("person", str(w["alice"].pk))
    read = set(reading.eligible_for(run).values_list("pk", flat=True))
    assert mine.pk in read and theirs.pk not in read


def test_only_the_person_or_a_manager_aims_at_a_person_and_never_at_one_who_did_not_agree(w):
    agree(w["alice"], "individual")
    assert _add(w["bob"], "connect", learner="coaching", about_person="alice@dimagi.com").status_code == 403
    assert _add(w["ca"], "connect", learner="coaching", about_person="bob@dimagi.com").status_code == 422
    assert _add(w["ca"], "connect", learner="coaching", about_person="nobody@dimagi.com").status_code == 422
    assert _add(w["ca"], "connect", learner="coaching", about_person="alice@dimagi.com").status_code == 200


def test_a_person_target_is_one_thing_and_once(w):
    agree(w["alice"], "individual")
    targets.add(w["coaching"], workspace=w["connect"], person=w["alice"], by=w["alice"])
    with pytest.raises(targets.TargetRefusedError):
        targets.add(w["coaching"], workspace=w["connect"], person=w["alice"], by=w["alice"])
    with pytest.raises(targets.TargetRefusedError):
        targets.add(w["coaching"], workspace=w["connect"], by=w["ca"])          # coaching is about someone
    with pytest.raises(targets.TargetRefusedError):
        targets.add(w["system"], workspace=w["connect"], person=w["alice"], by=w["ca"])
    assert BrainRun.objects.count() == 0
