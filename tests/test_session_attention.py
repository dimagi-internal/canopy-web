"""Whose move a session is — one verdict (`feed.attention`) every list row carries and
every surface reads: /ide, the session panel, the supervisor feed and the pushes.

Two halves: the precedence table, pinned on `feed.move_of` with plain `Facts`; and the
list read that stamps it, pinned through the API, with the case that motivated the
rewrite — an auto-started session a person has since replied in, whose agent asked
something, is on that person's feed as `yours/asks` (the old rule held it back as
"auto" forever, judged on its first turn).
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import feed, session_state
from apps.canopy_sessions.feed import Facts
from apps.canopy_sessions.models import Message, RunnerBinding, Session, SessionParticipant, SessionSeen
from apps.harness.models import Runner, Turn
from apps.harness.testing import enrolled
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

NOW = dt.datetime(2027, 1, 5, 12, 0, tzinfo=dt.UTC)
AGO = lambda **kw: NOW - dt.timedelta(**kw)  # noqa: E731

MENU = {"question": "Proceed?", "options": [{"number": 1, "label": "Yes"}], "source": "transcript"}


def verdict(**facts):
    return feed.move_of(Facts(**{"last_activity_at": AGO(minutes=1), **facts}), NOW)


def move(**facts):
    v = verdict(**facts)
    return v["move"], v["why"], v["qualifier"], v["blocking"]


def fault(**facts):
    """(move, delayed kind) — a fault is `working` with a marker, never a move of its own."""
    v = verdict(**facts)
    return v["move"], (v["delayed"] or {}).get("kind")


# --- the precedence table ------------------------------------------------------------

@pytest.mark.parametrize(("facts", "expected"), [
    # 1. a box that cannot move holds up a dialog or a turn: the box's, not the session's
    ({"runner_status": Runner.PAUSED, "waiting_on_you": True, "runner_name": "jj-laptop"},
     ("working", "waiting for jj-laptop", "", False)),
    ({"runner_status": Runner.DISCONNECTED, "turn_open": True, "runner_name": "jj-laptop"},
     ("working", "waiting for jj-laptop", "", False)),
    # ...even when the engine claims to run
    ({"runner_status": Runner.PAUSED, "turn_open": True, "in_flight": True, "runner_name": "box"},
     ("working", "waiting for box", "", False)),
    # 2. the person's own unsent text: theirs, blocking, outranks a dialog
    ({"prompt_blocked": True, "waiting_on_you": True}, ("yours", feed.PROMPT_HELD, "", True)),
    # 3. a dialog outranks work in flight
    ({"waiting_on_you": True, "in_flight": True}, ("yours", "waiting on your answer", "asks", True)),
    # 4. in flight
    ({"in_flight": True, "agent_spoke_last": True}, ("working", "", "", False)),
    # 5. the engine's flag, checked against how long it has been quiet
    ({"engine_running": True, "last_activity_at": AGO(minutes=5)}, ("working", "", "", False)),
    ({"engine_running": True, "last_activity_at": AGO(minutes=45)}, ("working", "", "", False)),
    ({"engine_running": True, "last_activity_at": AGO(hours=30), "agent_spoke_last": True},
     ("yours", "", "", False)),
    # 6. queued on a box that can take it
    ({"turn_open": True, "person_spoke_last": True}, ("working", "queued", "", False)),
    ({"turn_open": True, "runner_status": Runner.ONLINE}, ("working", "queued", "", False)),
    # 7. an explicit close outranks the inferred faults and yours below it
    ({"archived": True, "agent_spoke_last": True}, ("done", "closed", "", False)),
    ({"reap_state": "settled", "agent_spoke_last": True}, ("done", "settled", "", False)),
    ({"archived": True, "newest_turn_status": "failed"}, ("done", "closed", "", False)),
    ({"reported_back_at": AGO(minutes=2), "newest_turn_at": AGO(minutes=10), "agent_spoke_last": True},
     ("done", "reported back", "", False)),
    # ...but not a report back from before its newest turn started
    ({"reported_back_at": AGO(hours=2), "newest_turn_at": AGO(minutes=10), "agent_spoke_last": True},
     ("yours", "", "", False)),
    # 8. a person's turn failed or was lost: picked up by canopy, else theirs
    ({"newest_turn_status": "failed", "asked_by_person": True, "resuming": True},
     ("working", feed.RESUMING_WHY, "", False)),
    ({"newest_turn_status": "failed", "asked_by_person": True, "agent_spoke_last": True},
     ("yours", feed.STOPPED_PARTWAY, "", False)),
    ({"newest_turn_status": "lost", "asked_by_person": True}, ("yours", feed.STOPPED_PARTWAY, "", False)),
    # ...an unattended run's failure: the fleet's
    ({"newest_turn_status": "failed", "agent_spoke_last": True}, ("working", "", "", False)),
    ({"newest_turn_status": "lost"}, ("working", "", "", False)),
    # 9. the person spoke last and nothing picked it up: the fleet's
    ({"person_spoke_last": True}, ("working", "", "", False)),
    # ...not while its newest turn's reply may still be landing, or was open when the words were read
    ({"person_spoke_last": True, "newest_turn_status": "done", "newest_turn_finished_at": AGO(seconds=1)},
     ("working", feed.LANDING_WHY, "", False)),
    ({"person_spoke_last": True, "newest_turn_status": "running"}, ("working", feed.LANDING_WHY, "", False)),
    # 10. the agent handed back
    ({"agent_spoke_last": True}, ("yours", "", "", False)),
    # ...on a paused box with nothing held up there: still just yours
    ({"agent_spoke_last": True, "runner_status": Runner.PAUSED}, ("yours", "", "", False)),
    # ...unless what it did was answer its team's mail: said by email, nothing to do here
    ({"agent_spoke_last": True, "answered_team_mail": True}, ("done", feed.ANSWERED_BY_EMAIL, "", False)),
    ({"agent_spoke_last": True, "answered_team_mail": True, "handback": "asks", "handback_at": AGO(minutes=1)},
     ("yours", "", "asks", False)),
    ({"waiting_on_you": True, "answered_team_mail": True}, ("yours", "waiting on your answer", "asks", True)),
    # 11. nothing said yet
    ({}, ("done", "nothing said yet", "", False)),
])
def test_precedence(facts, expected):
    assert move(**facts) == expected
    assert verdict(**facts)["move"] in feed.MOVES


@pytest.mark.parametrize(("facts", "running"), [
    ({"in_flight": True}, True),
    ({"engine_running": True, "last_activity_at": AGO(minutes=5)}, True),
    ({"agent_spoke_last": True, "children_working": 1}, True),
    ({"turn_open": True}, False),
    ({"turn_open": True, "runner_status": Runner.PAUSED}, False),
    ({"engine_running": True, "last_activity_at": AGO(minutes=45)}, False),
    ({"person_spoke_last": True}, False),
    ({"newest_turn_status": "failed"}, False),
    ({"newest_turn_status": "failed", "resuming": True}, False),
])
def test_a_working_session_says_whether_anything_is_running(facts, running):
    v = verdict(**facts)
    assert (v["move"], v["running"]) == ("working", running)


def test_there_are_three_moves():
    assert feed.MOVES == ("working", "yours", "done")
    assert not hasattr(feed, "STUCK")


@pytest.mark.parametrize(("facts", "kind", "why"), [
    ({"newest_turn_status": "failed", "agent_spoke_last": True}, "failed", "last turn failed"),
    ({"newest_turn_status": "lost"}, "failed", "last turn failed"),
    ({"engine_running": True, "last_activity_at": AGO(minutes=45)}, "stalled", "no output for 30+ min"),
    ({"person_spoke_last": True}, "unpicked", "your message was never picked up"),
])
def test_each_fault_is_working_with_a_delayed_marker(facts, kind, why):
    v = verdict(**facts)
    assert (v["move"], v["blocking"]) == ("working", False)
    assert v["delayed"] == {"kind": kind, "why": why, "handled_by": "canopy", "investigation_id": None}
    # Who holds it, when an investigation does.
    held = verdict(**facts, investigation=(42, "Ada"))["delayed"]
    assert (held["handled_by"], held["investigation_id"]) == ("Ada", 42)


@pytest.mark.parametrize("status", [Runner.PAUSED, Runner.DISCONNECTED])
@pytest.mark.parametrize("facts", [
    {"engine_running": True, "last_activity_at": AGO(minutes=45)},
    {"person_spoke_last": True},
])
def test_a_stall_or_unpicked_message_on_a_parked_box_waits_for_the_box(facts, status):
    """A laptop that parked itself at a usage cap (or went offline) is not a fault canopy
    is "on": nothing would show the person why, and the row's page offers nothing. It
    reads as the box's, and so folds into its owner's one per-runner notice."""
    v = verdict(**facts, runner_status=status, runner_name="jj-mbp-cdp")
    assert (v["move"], v["why"], v["delayed"]) == ("working", "waiting for jj-mbp-cdp", None)


@pytest.mark.parametrize("facts", [
    {"in_flight": True}, {"agent_spoke_last": True}, {"waiting_on_you": True}, {"prompt_blocked": True},
    {"runner_status": Runner.PAUSED, "turn_open": True}, {"archived": True},
])
def test_no_marker_without_a_fault(facts):
    assert verdict(**facts)["delayed"] is None


def test_the_qualifier_is_the_agents_own_signal_for_the_turn_it_was_given_in():
    base = {"agent_spoke_last": True, "newest_turn_at": AGO(minutes=10)}
    assert move(**base, handback="asks", handback_at=AGO(minutes=1))[2] == "asks"
    assert move(**base, handback="finished", handback_at=AGO(minutes=1))[2] == "finished"
    # Said in an earlier turn: a newer turn has started since, so it is unknown again.
    assert move(**base, handback="finished", handback_at=AGO(hours=1))[2] == ""
    # Unknown stays plain yours: never guessed as finished.
    assert move(**base)[:3] == ("yours", "", "")


def test_unseen_is_agent_output_newer_than_the_viewers_last_look():
    said = {"agent_spoke_last": True, "last_activity_at": AGO(minutes=1)}
    assert feed.unseen(Facts(**said, seen_at=AGO(minutes=5)))
    assert not feed.unseen(Facts(**said, seen_at=AGO(seconds=10)))
    assert feed.unseen(Facts(**said))  # never opened, after tracking began
    # The person had the last word: nothing new to see.
    assert not feed.unseen(Facts(person_spoke_last=True, last_activity_at=AGO(minutes=1)))
    # Activity from before tracking began counts as seen (no bold wall on day one).
    assert not feed.unseen(Facts(agent_spoke_last=True,
                                 last_activity_at=feed.SEEN_TRACKING_SINCE - dt.timedelta(days=1)))


# --- the list read ------------------------------------------------------------------


@built_once
def world():
    jj = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    WorkspaceMembership.objects.create(user=jj, workspace=ws, role=WorkspaceMembership.OWNER)
    agent_user = User.objects.create_user("hal-bot", "hal@dimagi-ai.com", "pw")
    WorkspaceMembership.objects.create(user=agent_user, workspace=ws, role=WorkspaceMembership.EDITOR)
    agent = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=jj, user=agent_user)
    cloud = enrolled(Runner.objects.create(
        name="cloud-1", workspace=ws, kind=Runner.CLOUD, status=Runner.ONLINE, host="ec2",
        last_heartbeat_at=timezone.now(), owner=jj, location=Runner.CLOUD))
    c = Client()
    c.force_login(jj)
    return SimpleNamespace(jj=jj, ws=ws, agent=agent, agent_user=agent_user, cloud=cloud, c=c)


def _auto_session_the_person_replied_in(w, *, said="Which branch should I ship?"):
    """Started by a schedule in auto mode (it ran on its own), then jj replied in it from
    the web chat, and the agent answered with a question."""
    s = Session.objects.create(workspace=w.ws, agent=w.agent, title="nightly")
    SessionParticipant.objects.create(session=s, user=w.jj, role=SessionParticipant.EDITOR)
    RunnerBinding.objects.create(session=s, runner=w.cloud, session_key="uuid-1",
                                 live_seen_at=timezone.now())
    t0 = timezone.now() - dt.timedelta(hours=2)
    Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_SCHEDULER,
                        idempotency_key="sched", status=Turn.DONE, turn_mode="auto",
                        claimed_by=w.cloud, claimed_at=t0, finished_at=t0)
    reply = Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                                idempotency_key="reply", status=Turn.DONE, turn_mode="auto",
                                claimed_by=w.cloud, claimed_at=timezone.now(), finished_at=timezone.now(),
                                initiator_kind="user", initiator_user=w.jj)
    Message.objects.create(session=s, turn_index=0, role=Message.USER, plaintext="/hal:turn")
    Message.objects.create(session=s, turn_index=1, role=Message.ASSISTANT, plaintext="Ran the nightly.")
    Message.objects.create(session=s, turn_index=2, role=Message.USER, plaintext="Now ship it", typed=True)
    Message.objects.create(session=s, turn_index=3, role=Message.ASSISTANT, plaintext=said)
    return s, reply


def _row(w, s, path="/api/canopy-sessions/", **params):
    rows = w.c.get(path, {"reply": "true", **params}).json()
    return next((r for r in rows if r["id"] == str(s.id)), None)


@pytest.mark.django_db
def test_an_auto_session_the_person_replied_in_that_asks_is_on_their_feed(world):
    s, _reply = _auto_session_the_person_replied_in(world)
    assert feed.ran_on_its_own(s), "precondition: its first turn ran on its own"
    # The agent says it is asking (its own signal, in the turn it handed back in).
    r = world.c.post("/api/canopy-sessions/lineage/handback",
                     {"kind": "asks", "session_id": str(s.id)}, content_type="application/json")
    assert r.status_code == 200, r.content
    row = _row(world, s)
    assert row["attention"]["move"] == "yours"
    assert row["attention"]["qualifier"] == "asks"
    assert row["turn_mode"] == "auto"  # a facet, still shown
    assert row["feed_status"] == feed.WAITING


@pytest.mark.django_db
def test_ide_and_supervisor_read_the_same_verdict(world):
    """/ide reads `state=active&reply=true`, the feed `/me/sessions/?reply=true`: one row
    builder, one verdict — they cannot disagree on a session."""
    s, _ = _auto_session_the_person_replied_in(world)
    ide = _row(world, s, state="active")
    sup = _row(world, s, path="/api/me/sessions/", state="active")
    assert ide["attention"] == sup["attention"]
    assert ide["feed_status"] == sup["feed_status"] == feed.WAITING


@pytest.mark.django_db
def test_a_new_turn_makes_the_handback_unknown_again(world):
    s, _ = _auto_session_the_person_replied_in(world)
    Session.objects.filter(pk=s.pk).update(handback="finished",
                                           handback_at=timezone.now() - dt.timedelta(hours=1))
    Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                        idempotency_key="later", status=Turn.DONE, turn_mode="auto",
                        claimed_by=world.cloud, claimed_at=timezone.now(), finished_at=timezone.now())
    assert _row(world, s)["attention"]["qualifier"] == ""


@pytest.mark.django_db
def test_opening_a_session_marks_it_seen(world):
    s, _ = _auto_session_the_person_replied_in(world)
    assert _row(world, s)["attention"]["unseen"] is True
    assert world.c.get(f"/api/canopy-sessions/{s.id}").status_code == 200
    assert SessionSeen.objects.filter(session=s, user=world.jj).exists()
    assert _row(world, s)["attention"]["unseen"] is False


@pytest.mark.django_db
def test_an_agents_login_reading_it_is_not_a_person_seeing_it(world):
    from apps.canopy_sessions import seen

    s, _ = _auto_session_the_person_replied_in(world)
    seen.mark(s, world.agent_user)
    assert not SessionSeen.objects.filter(session=s).exists()


@pytest.mark.django_db
def test_the_agent_hands_back_through_its_own_live_turn(world):
    s, _ = _auto_session_the_person_replied_in(world)
    live = Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_API,
                               idempotency_key="live", status=Turn.RUNNING, claimed_by=world.cloud,
                               claimed_at=timezone.now())
    c = Client()
    c.force_login(world.agent_user)
    r = c.post("/api/canopy-sessions/lineage/handback", {"kind": "finished", "turn_id": str(live.pk)},
               content_type="application/json")
    assert r.status_code == 200, r.content
    s.refresh_from_db()
    assert s.handback == "finished" and s.handback_at is not None
    # And clears it.
    c.post("/api/canopy-sessions/lineage/handback", {"kind": "", "turn_id": str(live.pk)},
           content_type="application/json")
    s.refresh_from_db()
    assert s.handback == "" and s.handback_at is None


@pytest.mark.django_db
def test_a_stranger_cannot_hand_back_a_session(world):
    s, _ = _auto_session_the_person_replied_in(world)
    other = User.objects.create_user("x", "x@dimagi.com", "pw")
    c = Client()
    c.force_login(other)
    r = c.post("/api/canopy-sessions/lineage/handback", {"kind": "asks", "session_id": str(s.id)},
               content_type="application/json")
    assert r.status_code in (403, 404)
    s.refresh_from_db()
    assert s.handback == ""


@pytest.mark.django_db
def test_a_finished_handback_does_not_push_unless_the_session_asked_for_every_completion(world):
    from apps.push import services as push_services

    s, _ = _auto_session_the_person_replied_in(world, said="Shipped: PR merged.")
    Session.objects.filter(pk=s.pk).update(handback="finished", handback_at=timezone.now())
    s.refresh_from_db()
    assert push_services._worth_a_push(s, world.jj) is False
    Session.objects.filter(pk=s.pk).update(notify_every_completion=True)
    s.refresh_from_db()
    assert push_services._worth_a_push(s, world.jj) is True
    # An unqualified handback (unknown) pushes: never assume it was nothing.
    Session.objects.filter(pk=s.pk).update(handback="", handback_at=None, notify_every_completion=False)
    s.refresh_from_db()
    assert push_services._worth_a_push(s, world.jj) is True


@pytest.mark.django_db
def test_the_handback_is_kept_on_the_turn_and_provenance_counts_what_the_person_did_after(world):
    from apps.canopy_sessions import provenance
    s, reply = _auto_session_the_person_replied_in(world)
    first = Turn.objects.get(chat_session=s, idempotency_key="sched")
    Turn.objects.filter(pk=first.pk).update(handback="asks")     # the nightly asked; jj's reply answered it
    c = Client()
    c.force_login(world.agent_user)
    live = Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_API, idempotency_key="live2",
                               status=Turn.RUNNING, claimed_by=world.cloud, claimed_at=timezone.now(),
                               turn_mode="auto")
    Turn.objects.filter(pk=first.pk).update(created_at=timezone.now() - dt.timedelta(hours=2))
    Turn.objects.filter(pk=reply.pk).update(created_at=timezone.now() - dt.timedelta(minutes=5))
    assert c.post("/api/canopy-sessions/lineage/handback", {"kind": "finished", "turn_id": str(live.pk)},
                  content_type="application/json").status_code == 200
    live.refresh_from_db()
    assert live.handback == "finished"
    # jj asks for more after the agent said it was done: a scope extension.
    Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key="more",
                        status=Turn.QUEUED, initiator_kind="user", initiator_user=world.jj)
    assert provenance.of(s) == {
        "first_turn_mode": "auto", "started_on_its_own": True, "first_turn_completed_without_person": True,
        "person_turns_after": 2, "follow_ups_after_questions": 1, "scope_extensions": 1, "faults": 0}


def test_the_ide_reads_the_same_nothing_said_why_the_verdict_gives():
    """/ide keeps a session you just started (nothing said yet) in its tree by matching
    this `why` (`isNewSession`, frontend/src/pages/ide/ideTree.ts). Renaming one side
    alone would drop new sessions out of the tree again, silently."""
    from pathlib import Path

    ts = (Path(__file__).resolve().parents[1] / "frontend/src/pages/ide/ideTree.ts").read_text()
    assert feed.move_of(Facts())["why"] == feed.NOTHING_SAID
    assert f"export const NOTHING_SAID = '{feed.NOTHING_SAID}'" in ts
    # ...and the answered team email it keeps there too.
    assert f"export const ANSWERED_BY_EMAIL = '{feed.ANSWERED_BY_EMAIL}'" in ts


# --- a parent waiting on its managed children (`feed.move_of` step 11) ---------------
# Ada dispatches managed sessions, says she will pick up when they report back, and ends
# her turn. The children were green; the parent sat yellow ("your move") with nothing for
# the person to do. While they run it is `working`, "N managed sessions running".

@pytest.mark.parametrize(("facts", "expected"), [
    # the agent spoke last, children running: working, saying why
    ({"agent_spoke_last": True, "children_working": 1}, ("working", "1 managed session running")),
    ({"agent_spoke_last": True, "children_working": 3}, ("working", "3 managed sessions running")),
    # ...a plain or "finished" handback too
    ({"agent_spoke_last": True, "children_working": 2, "handback": "finished",
      "handback_at": AGO(minutes=1)}, ("working", "2 managed sessions running")),
    # an explicit question stays the person's move
    ({"agent_spoke_last": True, "children_working": 2, "handback": "asks",
      "handback_at": AGO(minutes=1)}, ("yours", "")),
    # a dialog always wins
    ({"waiting_on_you": True, "children_working": 2}, ("yours", "waiting on your answer")),
    # an explicit close wins
    ({"archived": True, "agent_spoke_last": True, "children_working": 2}, ("done", "closed")),
    # a fault the fleet owns is still reported as one
    ({"newest_turn_status": "failed", "children_working": 2}, ("working", "")),
    # no children running: unchanged
    ({"agent_spoke_last": True, "children_working": 0}, ("yours", "")),
])
def test_a_parent_waits_on_its_running_managed_children(facts, expected):
    v = verdict(**facts)
    assert (v["move"], v["why"]) == expected


def _parent_and_child(w, *, child_turn_status, ownership="managed", child_archived=False):
    parent = Session.objects.create(workspace=w.ws, agent=w.agent, title="conduct")
    SessionParticipant.objects.create(session=parent, user=w.jj, role=SessionParticipant.EDITOR)
    Message.objects.create(session=parent, turn_index=0, role=Message.USER, plaintext="dispatch it", typed=True)
    Message.objects.create(session=parent, turn_index=1, role=Message.ASSISTANT,
                           plaintext="Dispatched; I'll pick up when it reports back.")
    child = Session.objects.create(
        workspace=w.ws, agent=w.agent, title="child", parent_session=parent, relation="dispatch",
        ownership=ownership, status=Session.ARCHIVED if child_archived else Session.ACTIVE)
    Turn.objects.create(chat_session=child, idempotency_key=f"child-{child.pk}", status=child_turn_status,
                        claimed_by=w.cloud if child_turn_status != Turn.QUEUED else None,
                        claimed_at=timezone.now() if child_turn_status != Turn.QUEUED else None)
    return parent, child


@pytest.mark.django_db
@pytest.mark.parametrize("status", [Turn.QUEUED, Turn.CLAIMED, Turn.RUNNING])
def test_a_parent_with_a_running_managed_child_is_working_on_the_list(world, status):
    parent, _ = _parent_and_child(world, child_turn_status=status)
    row = _row(world, parent)
    assert row["attention"]["move"] == "working"
    assert row["attention"]["why"] == "1 managed session running"
    assert row["feed_status"] == ""  # off the supervisor feed


@pytest.mark.django_db
@pytest.mark.parametrize("kw", [
    {"child_turn_status": Turn.DONE},                       # the child finished
    {"child_turn_status": Turn.NEEDS_HUMAN},                # the child waits on a person itself
    {"child_turn_status": Turn.RUNNING, "ownership": "handoff"},  # a person drives it, not the parent
    {"child_turn_status": Turn.RUNNING, "child_archived": True},  # closed
])
def test_a_parent_whose_children_are_not_running_on_its_work_is_yours(world, kw):
    parent, _ = _parent_and_child(world, **kw)
    row = _row(world, parent)
    assert row["attention"]["move"] == "yours"
    assert row["feed_status"] == feed.WAITING


@pytest.mark.django_db
def test_prime_children_working_counts_per_parent_in_one_query(world, django_assert_num_queries):
    p1, _ = _parent_and_child(world, child_turn_status=Turn.RUNNING)
    Session.objects.create(workspace=world.ws, agent=world.agent, title="c2", parent_session=p1,
                           ownership="managed")
    c3 = Session.objects.create(workspace=world.ws, agent=world.agent, title="c3", parent_session=p1,
                                ownership="managed")
    Turn.objects.create(chat_session=c3, idempotency_key="c3", status=Turn.QUEUED)
    lone = Session.objects.create(workspace=world.ws, agent=world.agent, title="lone")
    rows = list(Session.objects.filter(pk__in=[p1.pk, lone.pk]))
    with django_assert_num_queries(1):
        session_state.prime_children_working(rows)
    got = {s.pk: s._children_working for s in rows}
    assert got == {p1.pk: 2, lone.pk: 0}


def test_children_why_reads_naturally():
    assert feed.children_why(1) == "1 managed session running"
    assert feed.children_why(4) == "4 managed sessions running"


# --- a managed child whose question its parent has (`feed.move_of` step 12) -----------
# A chain of managed sessions: the one at the bottom reported itself blocked to the agent
# managing it, and was also put to the person as "your move". One question, asked twice.

@pytest.mark.parametrize(("facts", "expected"), [
    ({"agent_spoke_last": True}, ("working", feed.ASKED_PARENT)),
    # handed back asking: it is the parent it asked
    ({"agent_spoke_last": True, "handback": "asks", "handback_at": AGO(minutes=1)}, ("working", feed.ASKED_PARENT)),
    # only the person can clear a dialog or their own stop
    ({"waiting_on_you": True}, ("yours", "waiting on your answer")),
    ({"agent_spoke_last": True, "stopped": True}, ("yours", "stopped")),
    ({"archived": True, "agent_spoke_last": True}, ("done", "closed")),
])
def test_a_managed_child_blocked_on_its_parent_is_not_the_persons_move(facts, expected):
    v = verdict(asked_parent=True, **facts)
    assert (v["move"], v["why"]) == expected
    assert not v["running"]


def _blocked_child(w, *, kind="blocked", ownership="managed", reported=dt.timedelta(minutes=1), **parent_fields):
    """A child whose turn ended after it reported `kind` to its parent, `reported` after that turn started."""
    parent = Session.objects.create(workspace=w.ws, agent=w.agent, title="conduct", **parent_fields)
    child = Session.objects.create(
        workspace=w.ws, agent=w.agent, title="child", parent_session=parent, relation="dispatch", ownership=ownership)
    SessionParticipant.objects.create(session=child, user=w.jj, role=SessionParticipant.EDITOR)
    Message.objects.create(session=child, turn_index=0, role=Message.USER, plaintext="do it")
    Message.objects.create(session=child, turn_index=1, role=Message.ASSISTANT, plaintext="Blocked: may I?")
    turn = Turn.objects.create(chat_session=child, idempotency_key=f"b-{child.pk}", status=Turn.DONE,
                               claimed_by=w.cloud, claimed_at=timezone.now(), finished_at=timezone.now())
    child.metadata = {"reports_back": [{"at": (turn.created_at + reported).timestamp(), "kind": kind, "final": False}]}
    child.save(update_fields=["metadata"])
    return child


@pytest.mark.django_db
def test_a_child_that_told_its_parent_it_is_blocked_is_off_the_feed(world):
    row = _row(world, _blocked_child(world))
    assert (row["attention"]["move"], row["attention"]["why"]) == ("working", feed.ASKED_PARENT)
    assert row["feed_status"] == ""


@pytest.mark.django_db
@pytest.mark.parametrize("kw", [
    {"kind": "progress"},                                    # it did not say it is blocked
    {"reported": dt.timedelta(minutes=-5)},                  # it reported in an earlier turn
    {"ownership": "handoff"},                                # a person drives it
    {"status": Session.ARCHIVED},                            # nobody is there to answer
    {"reap_state": "settled"},
    {"reported_back_at": timezone.now() + dt.timedelta(hours=1)},  # the parent finished since
])
def test_a_blocked_child_nobody_is_answering_stays_the_persons_move(world, kw):
    row = _row(world, _blocked_child(world, **kw))
    assert row["attention"]["move"] == "yours"
    assert row["feed_status"] == feed.WAITING


@pytest.mark.django_db
def test_prime_asked_parent_asks_nothing_unless_a_row_reported_blocked(world, django_assert_num_queries):
    lone = Session.objects.create(workspace=world.ws, agent=world.agent, title="lone")
    kids = [_blocked_child(world), _blocked_child(world)]
    with django_assert_num_queries(0):
        session_state.prime_asked_parent([lone])
    with django_assert_num_queries(1):
        session_state.prime_asked_parent([lone, *kids])
    assert [s._asked_parent for s in (lone, *kids)] == [False, True, True]
