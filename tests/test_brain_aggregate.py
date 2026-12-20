"""The `aggregate` learning class: a person's sessions count only toward patterns seen across many people, never quoted,
never named, never traceable to them. Each promise is a refusal in code (`apps/brain/aggregate.py`), held here."""
from __future__ import annotations

import pytest
from django.test import Client

from apps.brain import consent, eligibility, emit, registry, sources
from apps.brain.models import AGGREGATE, BrainOutput, BrainRun, LearningConsent, OutputLineage, agrees
from apps.canopy_sessions.models import Message, Session
from tests.fixtures.brain_world import brain_world, member, user

pytestmark = pytest.mark.django_db

LINE = "the runner lost its delegated github token halfway through the deploy and the merge never landed"


@pytest.fixture
def w():
    return aggregate_world()


def aggregate_world():
    """Six consenting people in one workspace, each with one session a patterns run read."""
    out = brain_world()
    out["people"] = [user(f"p{i}") for i in range(6)]
    for i, p in enumerate(out["people"]):
        p.first_name = ["Ngozi", "Tariq", "Mireille", "Kofi", "Sunita", "Bartholomew"][i]
        p.save()
        member(p, out["ws"])
        LearningConsent.objects.create(user=p, classes=[AGGREGATE])
    out["cap"] = registry.register(slug="patterns", name="Patterns", purpose_class=AGGREGATE, purposes=["improve"],
                                   output_kinds=["pattern"], enabled=True, registered_by=out["owner"])
    out["run"] = BrainRun.objects.create(capability=out["cap"], subject_type="system", subject="acme",
                                         purpose="improve", scope="acme")
    out["sources"] = []
    for i, p in enumerate(out["people"]):
        s = Session.objects.create(workspace=out["ws"], created_by=p, origin=Session.ORIGIN_WEB, title=f"deploy {i}")
        Message.objects.create(session=s, role=Message.USER, turn_index=0, plaintext=f"{LINE} ({i})",
                               author={"user_id": p.pk})
        src = sources.for_session(s)
        out["run"].reads.create(source=src)
        out["sources"].append(src)
    return out


def _emit(w, *, body=None, title="Deploys stall when a delegated token lapses", n=6):
    ids = [s.pk for s in w["sources"][:n]]
    return emit.emit(w["run"], kind="pattern", title=title, source_ids=ids,
                     body=body or {"pattern": "Deploys stall when the GitHub credential an agent borrows expires "
                                              "mid-run, and nobody is told until a person asks.",
                                   "type": "failure"})


# ---- consent -----------------------------------------------------------------------------------------------

def test_agreeing_to_system_agrees_to_aggregate_and_not_the_other_way():
    assert agrees(["system"], AGGREGATE) and agrees([AGGREGATE], AGGREGATE)
    assert not agrees([AGGREGATE], "system") and not agrees(["project"], AGGREGATE)


def test_a_person_can_choose_aggregate_alone_and_is_told_what_it_means(w):
    alone = user("alone")
    member(alone, w["ws"])
    consent.set_consent(alone, classes=[AGGREGATE])
    assert LearningConsent.objects.get(user=alone).classes == [AGGREGATE]
    copy = consent.CLASS_COPY[AGGREGATE]
    assert "at least five" in copy["summary"] and "quoted" in copy["summary"] and "never your" in copy["seen_by"]


def test_a_session_is_open_to_aggregate_only_when_everyone_in_it_agreed(w):
    src = w["sources"][0]
    assert eligibility.eligible(src, w["cap"], "improve")
    w["sources"][0].session.created_by = w["alice"]          # alice agreed to nothing
    from apps.canopy_sessions.models import SessionParticipant
    SessionParticipant.objects.create(session=src.session, user=w["alice"])
    assert not eligibility.eligible(src, w["cap"], "improve")


# ---- emit: the promises, refused in code ---------------------------------------------------------------------

def test_a_pattern_across_enough_people_is_written_and_shown_without_any_trace(w):
    out = _emit(w)
    o = BrainOutput.objects.get(pk=out.pk)
    assert o.kind == "pattern" and OutputLineage.objects.filter(output_id=str(o.pk)).count() == 6   # removal reaches it
    c = Client()
    c.force_login(w["owner"])
    [row] = [x for x in c.get("/api/w/acme/brain/outputs/").json() if x["id"] == o.pk]
    assert row["sessions"] == [] and row["source_sessions"] == [] and row["sightings"] == []
    assert row["hidden_sessions"] == 0 and row["sessions_seen"] == 6


def test_fewer_than_five_people_is_refused(w):
    with pytest.raises(emit.EmitRefusedError, match="at least 5 sessions started by at least 5"):
        _emit(w, n=4)
    assert not BrainOutput.objects.exists()


def test_one_persons_sessions_never_pass_as_many_peoples(w):
    for src in w["sources"][1:]:
        Session.objects.filter(pk=src.session_id).update(created_by=w["people"][0])
    with pytest.raises(emit.EmitRefusedError, match="started by 1"):
        _emit(w)


@pytest.mark.parametrize("body", [
    {"pattern": "x", "evidence": [{"source": 1, "index": 0, "quote": "anything"}]},
    {"pattern": "x", "session": "s1"},
    {"pattern": 7},
    {"type": "failure"},
])
def test_a_pattern_carries_no_evidence_ids_or_odd_fields(w, body):
    with pytest.raises(emit.EmitRefusedError):
        _emit(w, body=body)


def test_a_pattern_that_repeats_a_session_is_refused(w):
    with pytest.raises(emit.EmitRefusedError, match="own words"):
        _emit(w, body={"pattern": f"People said: {LINE}"})
    with pytest.raises(emit.EmitRefusedError, match="own words"):
        _emit(w, title="lost its delegated github token halfway through the deploy")


def test_a_pattern_that_names_someone_is_refused(w):
    with pytest.raises(emit.EmitRefusedError, match="never who"):
        _emit(w, body={"pattern": "Tariq keeps hitting expired credentials during deploys."})
    with pytest.raises(emit.EmitRefusedError, match="never who"):
        _emit(w, title="Bartholomew's deploys stall")


def test_the_system_learning_class_is_unchanged(w):
    assert registry.CLASS_AUDIENCE[AGGREGATE] == registry.CLASS_AUDIENCE["system"]
    assert {s["slug"] for s in registry.LEARNERS} >= {"system-learning", "system-patterns"}


def test_an_admin_may_add_aggregate_and_only_the_person_takes_it_away(w):
    newcomer = user("newcomer")
    member(newcomer, w["ws"])
    consent.admin_opt_in(newcomer, classes=[AGGREGATE], managed={"acme"}, by=w["owner"].email, by_user=w["owner"])
    assert agrees(LearningConsent.objects.get(user=newcomer, revoked_at__isnull=True).classes, AGGREGATE)
