"""Direct turns a person includes in coaching, one by one.

A direct turn (`Turn.ORIGIN_LOCAL`) is a person's own Claude Code session that used an agent; its
transcript is the turn's, not a `Session`'s, so no session leg reaches it. The person includes one
(`PUT /api/people/me/coaching/direct-sessions/{turn_id}`) and a coach reads it through the turn
routes only while every condition of `access.coach_readable_direct_turns` holds. Nothing is included
by default, and nothing else of the person's laptop opens.
"""
from __future__ import annotations

import json
import uuid

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.brain.models import LearningConsent
from apps.canopy_sessions.models import CoachingInclusion, CoachingOptIn, CoachingRole, Session
from apps.contacts.models import PersonAuditEvent
from apps.contacts.services import person_for
from apps.harness import ledger
from apps.harness.models import Turn
from apps.tokens.models import PersonalToken
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace
from apps.workspaces.models import WorkspaceMembership as M
from tests.fixtures.built_once import built_once
from tests.fixtures.session_world import coach_in_turn
from tests.fixtures.accounts import logged_in as _c

pytestmark = pytest.mark.django_db

ME = "/api/people/me/coaching/direct-sessions/"


def _u(name):
    u = User.objects.create_user(name, f"{name}@example.org", "pw")
    person_for(user=u)
    return u


def _direct(agent, person, *, key=None, transcript=True, **extra):
    turn = Turn.objects.create(
        agent=agent, origin=Turn.ORIGIN_LOCAL, routing=Turn.LOCAL_ONLY, idempotency_key=uuid.uuid4().hex,
        status=Turn.DONE, started_at=timezone.now(), finished_at=timezone.now(), enqueued_by=person,
        session_key=key or uuid.uuid4().hex, initiator_kind="user", initiator_via="local",
        initiator_assurance="pat", initiator_user=person,
        origin_ref={"cwd": "/home/x/work/repo"}, **extra)
    if transcript:
        ledger.append_transcript(turn, [json.dumps({"type": "user", "message": {"role": "user",
                                                                                 "content": "my words"}})])
    return turn


@built_once
def w():
    owner = _u("owner")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    other = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=owner)
    wsvc.ensure_member(ws, owner, M.OWNER)
    wsvc.ensure_member(other, owner, M.OWNER)
    people = {n: _u(n) for n in ("lili", "bo", "mate")}
    for p in people.values():
        wsvc.ensure_member(ws, p, M.EDITOR)
        wsvc.ensure_member(other, p, M.EDITOR)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=owner)
    hal.user = _u("hal_login")
    hal.save(update_fields=["user"])
    wsvc.ensure_member(ws, hal.user, M.EDITOR)
    zed = Agent.objects.create(slug="zed", name="Zed", workspace=other, owner=owner)
    trellis = Agent.objects.create(slug="trellis", name="Trellis", workspace=ws, owner=owner)
    trellis.user = _u("coach_login")
    trellis.save(update_fields=["user"])
    wsvc.ensure_member(ws, trellis.user, M.EDITOR)
    wsvc.ensure_member(other, trellis.user, M.EDITOR)   # a member there, but it coaches only acme
    CoachingRole.objects.create(workspace=ws, agent=trellis)
    for name in ("lili", "bo"):
        CoachingOptIn.objects.create(user=people[name], set_by=people[name])
    return {"ws": ws, "owner": owner, **people, "hal": hal, "zed": zed, "trellis": trellis,
            "lilis": _direct(hal, people["lili"]), "bos": _direct(hal, people["bo"])}


def _include(user, turn):
    return _c(user).put(f"{ME}{turn.pk}")


def _exclude(user, turn):
    return _c(user).delete(f"{ME}{turn.pk}")


def _reads(client, turn) -> bool:
    return client.get(f"/api/harness/turns/{turn.pk}/messages").status_code == 200


def _listed(client, person) -> set:
    r = client.get(f"/api/people/session-reviewers/granted-to-me/{person.pk}/direct-sessions/")
    assert r.status_code == 200, r.content
    return {s["turn_id"] for s in r.json()["sessions"]}


# ---- the person's list and acts ----------------------------------------------------------------------------

def test_the_person_sees_their_own_direct_sessions_none_included(w):
    resumed = _direct(w["hal"], w["lili"], key=w["lilis"].session_key)
    _direct(w["hal"], w["lili"], transcript=False)                       # nothing to read: not listed
    r = _c(w["lili"]).get(ME)
    assert r.status_code == 200
    body = r.json()
    assert body["learning_mode"] is True
    rows = body["sessions"]
    assert [x["turn_id"] for x in rows] == [str(resumed.pk)]           # one row per session, named by its newest
    row = rows[0]
    assert row["included"] is False and row["parts"] == 2
    assert row["agent"] == "hal" and row["agent_name"] == "Hal" and row["folder"] == "repo"
    assert row["started_at"] <= row["last_activity_at"]


# ---- one switch per session -------------------------------------------------------------------------------

def _coach_ids(w, who="lili"):
    return _listed(coach_in_turn(w["trellis"], asked_by=w[who]), w[who])


def test_including_a_session_covers_every_part_even_one_resumed_later(w):
    key = w["lilis"].session_key
    second = _direct(w["hal"], w["lili"], key=key)
    assert _include(w["lili"], w["lilis"]).status_code == 200            # by any of its turns
    later = _direct(w["hal"], w["lili"], key=key)                        # resumed after it was switched on
    coach = coach_in_turn(w["trellis"], asked_by=w["lili"])
    assert all(_reads(coach, t) for t in (w["lilis"], second, later))
    r = coach.get(f"/api/people/session-reviewers/granted-to-me/{w['lili'].pk}/direct-sessions/").json()
    parts = {s["turn_id"]: (s["part"], s["parts"]) for s in r["sessions"]}
    assert parts == {str(w["lilis"].pk): (1, 3), str(second.pk): (2, 3), str(later.pk): (3, 3)}
    mine = _c(w["lili"]).get(ME).json()["sessions"]
    assert len(mine) == 1 and mine[0]["included"] is True and mine[0]["parts"] == 3
    events = PersonAuditEvent.objects.filter(person=person_for(user=w["lili"]),
                                             event_type="coachingInclusion.included")
    assert events.count() == 1                                            # one act, audited once


def test_excluding_a_session_removes_every_part(w):
    key = w["lilis"].session_key
    second = _direct(w["hal"], w["lili"], key=key)
    _include(w["lili"], second)
    later = _direct(w["hal"], w["lili"], key=key)
    assert _exclude(w["lili"], later).status_code == 200                 # by a part made after the include
    assert not CoachingInclusion.objects.filter(revoked_at__isnull=True).exists()
    coach = coach_in_turn(w["trellis"], asked_by=w["lili"])
    assert not any(_reads(coach, t) for t in (w["lilis"], second, later))
    assert _coach_ids(w) == set()


def test_another_session_stays_out(w):
    _include(w["lili"], w["lilis"])
    other_key = _direct(w["hal"], w["lili"])                              # another Claude session
    other_agent = _direct(w["trellis"], w["lili"], key=w["lilis"].session_key)  # same key, another agent
    coach = coach_in_turn(w["trellis"], asked_by=w["lili"])
    assert not _reads(coach, other_key)
    assert _coach_ids(w) == {str(w["lilis"].pk)}
    assert str(other_agent.pk) not in _coach_ids(w)


def test_another_persons_colliding_session_key_is_never_covered(w):
    bos = _direct(w["hal"], w["bo"], key=w["lilis"].session_key)
    _include(w["lili"], w["lilis"])
    for_bo = coach_in_turn(w["trellis"], reads_for=w["bo"])
    assert not _reads(for_bo, bos)
    assert _coach_ids(w, "bo") == set()
    assert _exclude(w["lili"], bos).status_code == 404


def test_including_and_excluding_is_audited(w):
    lili = w["lili"]
    r = _include(lili, w["lilis"])
    assert r.status_code == 200 and r.json()["sessions"][0]["included"] is True
    assert _include(lili, w["lilis"]).status_code == 200                 # idempotent
    assert CoachingInclusion.objects.filter(user=lili, revoked_at__isnull=True).count() == 1
    r = _exclude(lili, w["lilis"])
    assert r.status_code == 200 and r.json()["sessions"][0]["included"] is False
    events = list(PersonAuditEvent.objects.filter(person=person_for(user=lili),
                                                  event_type__startswith="coachingInclusion")
                  .values_list("event_type", flat=True))
    assert sorted(events) == ["coachingInclusion.excluded", "coachingInclusion.included"]


def test_another_persons_turn_cannot_be_included_or_excluded(w):
    assert _include(w["lili"], w["bos"]).status_code == 404
    assert _exclude(w["lili"], w["bos"]).status_code == 404
    assert _include(w["lili"], type("T", (), {"pk": uuid.uuid4()})()).status_code == 404
    assert not CoachingInclusion.objects.exists()


def test_a_turn_that_is_not_direct_cannot_be_included(w):
    cloud = Turn.objects.create(agent=w["hal"], origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key="c1",
                                status=Turn.DONE, initiator_kind="user", initiator_via="chat",
                                initiator_assurance="session", initiator_user=w["lili"])
    ledger.append_transcript(cloud, ['{"type": "user"}'])
    assert _include(w["lili"], cloud).status_code == 404
    assert str(cloud.pk) not in {x["turn_id"] for x in _c(w["lili"]).get(ME).json()["sessions"]}


def test_only_the_person_may_list_or_include(w):
    pat, _ = PersonalToken.create_for_user(user=w["trellis"].user, label="x")
    agent = Client(HTTP_AUTHORIZATION=f"Bearer {pat}")
    assert agent.get(ME).status_code == 403
    assert agent.put(f"{ME}{w['lilis'].pk}").status_code == 403
    coach = coach_in_turn(w["trellis"], asked_by=w["lili"])
    assert coach.put(f"{ME}{w['lilis'].pk}").status_code == 403
    assert not CoachingInclusion.objects.exists()


# ---- the coach's read ------------------------------------------------------------------------------------

def test_not_included_the_coach_cannot_read_or_list_it(w):
    coach = coach_in_turn(w["trellis"], asked_by=w["lili"])
    assert not _reads(coach, w["lilis"])
    assert coach.get(f"/api/harness/turns/{w['lilis'].pk}/transcript").status_code != 200
    assert _listed(coach, w["lili"]) == set()


def test_included_the_coach_reads_and_lists_it(w):
    assert _include(w["lili"], w["lilis"]).status_code == 200
    coach = coach_in_turn(w["trellis"], asked_by=w["lili"])
    assert _reads(coach, w["lilis"])
    assert b"my words" in b"".join(coach.get(f"/api/harness/turns/{w['lilis'].pk}/transcript").streaming_content)
    assert _listed(coach, w["lili"]) == {str(w["lilis"].pk)}
    # only that one: another direct session of theirs stays closed
    other = _direct(w["hal"], w["lili"])
    assert not _reads(coach, other)


def test_excluded_the_next_read_is_refused(w):
    _include(w["lili"], w["lilis"])
    coach = coach_in_turn(w["trellis"], asked_by=w["lili"])
    assert _reads(coach, w["lilis"])
    _exclude(w["lili"], w["lilis"])
    assert not _reads(coach, w["lilis"])
    assert _listed(coach, w["lili"]) == set()


def test_without_learning_mode_an_included_turn_is_not_read(w):
    _include(w["lili"], w["lilis"])
    CoachingOptIn.objects.filter(user=w["lili"]).update(revoked_at=timezone.now())
    assert _c(w["lili"]).get(ME).json()["learning_mode"] is False
    coach = coach_in_turn(w["trellis"], asked_by=w["lili"])
    assert not _reads(coach, w["lilis"])
    assert _listed(coach, w["lili"]) == set()


def test_a_workspace_outside_the_coachs_scope_is_refused(w):
    theirs = _direct(w["zed"], w["lili"])
    assert _include(w["lili"], theirs).status_code == 200      # theirs to include; it opens nothing by itself
    coach = coach_in_turn(w["trellis"], asked_by=w["lili"])
    assert not _reads(coach, theirs)
    assert _listed(coach, w["lili"]) == set()


def test_consent_that_denies_coaching_there_is_honoured(w):
    _include(w["lili"], w["lilis"])
    LearningConsent.objects.create(user=w["lili"], classes=["individual"], workspaces=["elsewhere"],
                                   include_new=False, known_workspaces=["acme", "elsewhere"])
    coach = coach_in_turn(w["trellis"], asked_by=w["lili"])
    assert not _reads(coach, w["lilis"])


def test_a_sensitive_turn_is_never_offered_nor_read(w):
    sealed = Session.objects.create(workspace=w["ws"], created_by=w["lili"], agent=w["hal"],
                                    metadata={"runner_requirements": ["sensitive_data"]})
    turn = _direct(w["hal"], w["lili"], parent_session=sealed)
    assert str(turn.pk) not in {x["turn_id"] for x in _c(w["lili"]).get(ME).json()["sessions"]}
    assert _include(w["lili"], turn).status_code == 404
    CoachingInclusion.objects.create(user=w["lili"], turn=turn)      # even if a row existed
    coach = coach_in_turn(w["trellis"], asked_by=w["lili"])
    assert not _reads(coach, turn)
    assert _listed(coach, w["lili"]) == set()


def test_a_turn_dispatched_for_one_person_reads_only_theirs(w):
    _include(w["lili"], w["lilis"])
    _include(w["bo"], w["bos"])
    for_bo = coach_in_turn(w["trellis"], reads_for=w["bo"])
    assert not _reads(for_bo, w["lilis"])
    assert _listed(for_bo, w["lili"]) == set()
    assert _reads(for_bo, w["bos"])                              # its own person's, past the reach
    asked_by_lili = coach_in_turn(w["trellis"], asked_by=w["lili"])
    assert not _reads(asked_by_lili, w["bos"])


def test_a_sweep_nobody_asked_reads_no_transcript(w):
    _include(w["lili"], w["lilis"])
    sweep = coach_in_turn(w["trellis"])
    assert not _reads(sweep, w["lilis"])
    assert _listed(sweep, w["lili"]) == set()


def test_nobody_else_gains_anything(w):
    _include(w["lili"], w["lilis"])
    mate = _c(w["mate"])
    assert not _reads(mate, w["lilis"])
    assert _listed(mate, w["lili"]) == set()
    other_agent = coach_in_turn(w["hal"], asked_by=w["lili"])       # an agent that is no coach
    assert _listed(other_agent, w["lili"]) == set()
    pat, _ = PersonalToken.create_for_user(user=w["trellis"].user, label="stored")
    stored = Client(HTTP_AUTHORIZATION=f"Bearer {pat}")              # the coach's login outside a turn
    assert not _reads(stored, w["lilis"])
    assert _listed(stored, w["lili"]) == set()
