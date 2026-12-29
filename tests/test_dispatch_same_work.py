"""Dispatching work an agent already has open says so (`harness.same_work`).

Two sessions given one pull request each did the whole of it, neither hearing of the
other. The dispatch answers with the open work on the same thing, and only with what
the sender may read.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent, AgentGrant, AgentTask
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.canopy_sessions.participants import ensure_participant
from apps.harness import caller_context
from apps.harness.models import Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
PR = "https://github.com/acme/shop/pull/41"


@built_once
def w():
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    asker = User.objects.create_user("al", "al@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="D", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(user=asker, workspace=ws, role=WorkspaceMembership.EDITOR)
    agent = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=owner)
    AgentGrant.objects.create(agent=agent, kind=AgentGrant.PERSON, user=asker, role="read_write")
    other = Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=owner)
    return {"owner": owner, "asker": asker, "ws": ws, "hal": agent, "eva": other}


def _open(w, prompt, *, by="asker", agent="hal", status=Turn.RUNNING, **kw):
    return Turn.objects.create(agent=w[agent], origin=Turn.ORIGIN_API, idempotency_key=f"t{Turn.objects.count()}",
                               prompt=prompt, status=status, enqueued_by=w[by], initiator_user=w[by], **kw)


def _dispatch(w, prompt, *, by="asker"):
    c = Client()
    c.force_login(w[by])
    r = c.post("/api/harness/turns/", {"agent_slug": "hal", "origin": "manual", "prompt": prompt,
                                       "idempotency_key": f"d{Turn.objects.count()}"},
               content_type="application/json")
    assert r.status_code == 201, r.content
    return r.json()["also_open"]


def test_the_sender_is_shown_the_open_work_on_the_same_pull_request(w):
    session = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["asker"])
    running = _open(w, f"Land {PR} please", canopy_session=session)
    _open(w, "Land https://github.com/acme/shop/pull/42")  # another one
    _open(w, f"Review {PR}", agent="eva")  # another agent's
    assert _dispatch(w, "shop#41 is failing its checks: fix it") == [{
        "turn_id": str(running.pk), "status": "running", "about": ["shop#41"],
        "created_at": running.created_at.isoformat().replace("+00:00", "Z"), "canopy_session_id": str(session.pk)}]


def test_a_board_task_is_a_subject_and_alike_words_are_not(w):
    task = AgentTask.objects.create(agent=w["hal"], title="Fix the login", workspace=w["ws"])
    _open(w, f"Do {task.key} in UTF-8")
    assert [o["about"] for o in _dispatch(w, f"Please finish {task.key}, UTF-8")] == [[task.key]]
    assert _dispatch(w, "Write UTF-8") == []
    assert _dispatch(w, "Fix the login page's button") == []


def test_only_what_the_sender_may_read_is_told(w):
    _open(w, f"Land {PR}", by="owner")
    assert _dispatch(w, f"Land {PR}") == []  # an editor does not read the owner's dispatch
    # Nor a private chat of the owner's with the agent, whoever runs the workspace.
    private = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["asker"])
    ensure_participant(private, w["asker"], SessionParticipant.OWNER)
    chat = Turn.objects.create(chat_session=private, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key="chat", status=Turn.RUNNING,
                               prompt=f"about {PR}", enqueued_by=w["asker"], initiator_user=w["asker"])
    told = {o["turn_id"] for o in _dispatch(w, f"Land {PR}", by="owner")}
    assert told and str(chat.pk) not in told
    assert str(chat.pk) in {o["turn_id"] for o in _dispatch(w, f"Land {PR}")}


def test_finished_work_counts_only_while_its_session_is_open_and_recent(w):
    session = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["asker"])
    done = _open(w, f"Land {PR}", status=Turn.DONE, canopy_session=session)
    _open(w, f"Land {PR}", status=Turn.DONE)  # left no session to send to
    assert [o["turn_id"] for o in _dispatch(w, f"Land {PR}")] == [str(done.pk)]
    Turn.objects.exclude(pk=done.pk).delete()
    Session.objects.filter(pk=session.pk).update(status=Session.ARCHIVED)
    assert _dispatch(w, f"Land {PR}") == []
    Turn.objects.exclude(pk=done.pk).delete()
    Session.objects.filter(pk=session.pk).update(status=Session.ACTIVE)
    Turn.objects.filter(pk=done.pk).update(created_at=timezone.now() - dt.timedelta(hours=25))
    assert _dispatch(w, f"Land {PR}") == []


# ---- each session is told too, as its next prompt arrives ---------------------------

def _told(turn):
    """What the caller envelope of `turn` says of other sessions on its work (`situational_tools`, which the canopy
    plugin prints beside every prompt)."""
    turn.refresh_from_db()
    return [t["use_when"] for t in caller_context.build(turn)["situational_tools"]["tools"]
            if t["name"] == "canopy_sessions_send"]


def _session(w, **kw):
    return Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["asker"], **kw)


def test_the_older_session_hears_of_the_newer_one_at_its_next_message_and_no_turn_is_started(w):
    older, newer = _session(w), _session(w)
    _open(w, f"Land {PR} please", canopy_session=older, status=Turn.DONE)
    second = _open(w, "Fix shop#41's checks", canopy_session=newer)
    turns = Turn.objects.count()
    # "Carry on" names nothing itself: the session's earlier turn does.
    carry_on = Turn.objects.create(chat_session=older, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key="next",
                                   prompt="Carry on", status=Turn.RUNNING, initiator_user=w["asker"], initiator_kind="user")
    [line] = _told(carry_on)
    assert str(newer.pk) in line and "shop#41" in line and str(older.pk) not in line
    assert len(line) <= 240                                 # what the plugin prints of it
    [line] = _told(second)
    assert str(older.pk) in line and str(newer.pk) not in line
    assert Turn.objects.count() == turns + 1                # only the message sent above

    Turn.objects.filter(pk=second.pk).update(status=Turn.DONE)
    assert _told(carry_on) != []                            # still open
    Session.objects.filter(pk=newer.pk).update(status=Session.ARCHIVED)
    assert _told(carry_on) == []


def test_a_session_is_not_told_of_one_its_asker_may_not_read(w):
    mine, theirs = _session(w), _session(w)
    here = _open(w, f"Land {PR}", canopy_session=mine)
    there = _open(w, f"Land {PR}", by="owner", canopy_session=theirs)
    assert _told(here) == []                                # an editor does not read the owner's dispatch
    assert str(mine.pk) in _told(there)[0]                  # the owner reads both
    Turn.objects.filter(pk=there.pk).update(capability="read")
    assert _told(there) == []                               # a confined turn may not either


def test_a_conversation_and_the_ones_it_started_are_no_surprise_to_each_other(w):
    parent = _session(w)
    child = _session(w, parent_session=parent)
    asked = _open(w, f"Land {PR}", canopy_session=parent)
    dispatched = _open(w, f"Land {PR}", canopy_session=child, parent_session=parent)
    assert _told(asked) == [] and _told(dispatched) == []


def test_many_sessions_on_one_thing_still_fit_the_line(w):
    here = _open(w, f"Land {PR}", canopy_session=_session(w))
    for _ in range(4):
        _open(w, f"Land {PR}", canopy_session=_session(w))
    [line] = _told(here)
    assert len(line) <= 240 and "2 more" in line


# ---- a task named by its card or by the agent's own number for it ---------------------

def _card(w, ext_id, agent="hal", **kw):
    return AgentTask.objects.create(agent=w[agent], created_by_agent=w[agent], ext_id=ext_id, title=f"Card {ext_id}",
                                    workspace=w["ws"], **kw)


def _dispatch_onto(w, ext_id, prompt="Send the test message"):
    c = Client()
    c.force_login(w["asker"])
    r = c.post("/api/harness/turns/", {"agent_slug": "hal", "origin": "manual", "prompt": prompt,
                                       "idempotency_key": f"d{Turn.objects.count()}",
                                       "origin_ref": {"task_ext_id": ext_id}}, content_type="application/json")
    assert r.status_code == 201, r.content
    return r.json()["also_open"]


def test_two_dispatches_onto_one_card_hear_of_each_other(w):
    _card(w, "T27")
    _card(w, "T28")
    assert _dispatch_onto(w, "T27", "Send ONE test message") == []
    first = Turn.objects.get()
    assert [(o["turn_id"], o["about"]) for o in _dispatch_onto(w, "T27")] == [(str(first.pk), ["T27"])]
    assert _dispatch_onto(w, "T28") == []                   # another card


@pytest.mark.parametrize("prompt", ["Finish T27 now", "(T27)", "T27: send it", "Do {key}"])
def test_a_card_is_the_same_thing_however_each_turn_names_it(w, prompt):
    card = _card(w, "T27")
    _open(w, prompt.format(key=card.key))
    assert [o["about"] for o in _dispatch_onto(w, "T27")] == [["T27"]]
    assert [o["about"] for o in _dispatch(w, "Close T27")][0] == ["T27"]


@pytest.mark.parametrize("prompt", ["PT27", "T27-b", "x-T27", "T270", "T99"])
def test_what_only_looks_like_the_number_is_not_the_card(w, prompt):
    _card(w, "T27")
    _open(w, f"About {prompt}")
    assert _dispatch_onto(w, "T27") == []


def test_another_agents_card_with_the_same_number_is_another_card(w):
    _card(w, "T27")
    _card(w, "T27", agent="eva")
    _open(w, "Do T27", agent="eva")
    assert _dispatch_onto(w, "T27") == []


def test_the_session_already_on_a_card_hears_of_the_second_one(w):
    _card(w, "T27")
    older, newer = _session(w), _session(w)
    here = _open(w, "Send it", canopy_session=older, task_ext_ids=["T27"])
    _open(w, "Send it again", canopy_session=newer, task_ext_ids=["T27"])
    [line] = _told(here)
    assert str(newer.pk) in line and "T27" in line


@pytest.mark.parametrize("first, second", [("t27", "T27"), ("t27", "t27"), ("{key}", "T27"), ("{key}", "{key}"),
                                           ("{low}", "t27")])
def test_a_dispatch_names_the_card_as_the_board_finds_it(w, first, second):
    card = _card(w, "T27")
    first, second = (x.format(key=card.key, low=card.key.lower()) for x in (first, second))
    assert _dispatch_onto(w, first) == []
    assert [o["about"] for o in _dispatch_onto(w, second)] == [[second.upper()]]      # in the sender's own words


@pytest.mark.parametrize("prompt", [None, "Finish T27"])
def test_a_card_another_agent_filed_for_this_one_is_the_same_card(w, prompt):
    AgentTask.objects.create(agent=w["hal"], created_by_agent=w["eva"], ext_id="T27", title="Card", workspace=w["ws"])
    first = (_dispatch_onto(w, "T27") if prompt is None else _dispatch(w, prompt))
    again = (_dispatch_onto(w, "T27") if prompt is None else _dispatch(w, prompt))
    assert first == [] and [o["about"] for o in again] == [["T27"]]


def test_its_own_card_comes_before_one_it_was_given_with_the_same_number(w):
    own = _card(w, "T27")
    given = AgentTask.objects.create(agent=w["hal"], created_by_agent=w["eva"], ext_id="T27", title="Card",
                                     workspace=w["ws"])
    _open(w, f"Do {given.key}")
    assert _dispatch_onto(w, "T27") == []
    assert [o["about"] for o in _dispatch(w, f"Do {own.key}")] == [[own.key]]


@pytest.mark.parametrize("prompt", ["Report on card T27 on eva's board", "Report on T27 on Eva\u2019s board ({theirs})",
                                    "Report on T27 ({theirs})"])
def test_a_number_said_of_another_board_is_not_this_agents_card(w, prompt):
    _card(w, "T27")
    theirs = _card(w, "T27", agent="eva")
    _open(w, "Do T27")
    assert _dispatch(w, prompt.format(theirs=theirs.key)) == []
