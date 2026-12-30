"""The shared turn-status projection — the one answer every channel renders.

Drives all thirteen states through `derive`, which is pure, so none of this needs
a fleet, a socket or a Slack workspace. The channel-specific renderers are
tested where they live (`test_slack.py` for the mrkdwn line, the kit's own
tests for the chat panel); what is pinned here is the STATE, because that is
the thing three channels now agree on.
"""
from __future__ import annotations

import datetime as dt
import types

import pytest

from apps.harness import turn_status as ts
from apps.harness.models import Turn


class _Runner:
    """Just enough runner for the projection: it reads names and reachability."""

    def __init__(self, name="jj-mbp", reachable=True, last_heartbeat_at=None, rid="r1"):
        self.name = name
        self.is_reachable = reachable
        self.last_heartbeat_at = last_heartbeat_at
        self.id = rid


def _turn(status=Turn.QUEUED, *, claimed=None, pinned=None, agent_slug=None,
          result_note="", finished_at=None):
    """A Turn stand-in. `derive` only reads attributes, never the DB, which is
    the point of keeping it pure."""
    t = types.SimpleNamespace(
        status=status,
        chat_session_id=None,
        chat_session=None,
        agent_id=1 if agent_slug else None,
        agent=types.SimpleNamespace(slug=agent_slug) if agent_slug else None,
        claimed_by_id=1 if claimed else None,
        claimed_by=claimed,
        pinned_runner_id=1 if pinned else None,
        pinned_runner=pinned,
        result_note=result_note,
        finished_at=finished_at,
    )
    return t


def _reach(kind, runners=(), blocked_by_requirements=False):
    return types.SimpleNamespace(kind=kind, runners=list(runners),
                                 blocked_by_requirements=blocked_by_requirements)


# -- the three queued states: same wait, different thing to do about it --------

def test_queued_with_a_live_runner_is_picking_up():
    r = _Runner("jj-mbp")
    st = ts.derive(_turn(Turn.QUEUED), reach=_reach("live", [r]))
    assert st.state == ts.PICKING_UP
    assert st.runners == ("jj-mbp",)
    assert st.pending and not st.settled
    # Nothing for a person to do — this one resolves itself.
    assert not st.stuck


def test_queued_pinned_runner_names_the_pin_not_the_cascade():
    pinned = _Runner("cloud-1")
    other = _Runner("jj-mbp")
    st = ts.derive(_turn(Turn.QUEUED, pinned=pinned), reach=_reach("live", [other]))
    assert st.state == ts.PICKING_UP
    assert st.runners == ("cloud-1",)


def test_queued_with_offline_runners_is_waiting_on_one():
    st = ts.derive(_turn(Turn.QUEUED), reach=_reach("offline", [_Runner("jj-mbp")]))
    assert st.state == ts.WAITING_RUNNER
    assert st.runners == ("jj-mbp",)
    # The distinction that matters: a person has to act.
    assert st.stuck


def test_queued_on_a_signed_out_runner_says_so_instead_of_picking_up():
    """A runner online with no Claude login must not read "Picking this up on
    acedimagi-mbp-cdp…" when every message would come back as
    "Not logged in · Please run /login"."""
    st = ts.derive(_turn(Turn.QUEUED), reach=_reach("signed_out", [_Runner("acedimagi-mbp-cdp")]))
    assert st.state == ts.SIGNED_OUT
    assert st.runners == ("acedimagi-mbp-cdp",)
    # Waiting will not fix it: someone has to sign in.
    assert st.stuck and st.pending and not st.settled


def test_queued_with_no_covering_runner_is_unrouted():
    st = ts.derive(_turn(Turn.QUEUED, agent_slug="hal"), reach=_reach("config", []))
    assert st.state == ts.UNROUTED
    assert st.agent_slug == "hal"
    assert st.stuck


def test_queued_with_no_reach_computed_falls_to_unrouted_not_a_crash():
    """`reach=None` means nobody asked. Claiming a live runner on no evidence
    is the fail-open shape this projection exists to remove, so the honest
    answer is the pessimistic one."""
    st = ts.derive(_turn(Turn.QUEUED), reach=None)
    assert st.state == ts.UNROUTED


# -- queued behind the turn ahead ---------------------------
#
# A live runner WILL take these, but `claim_next_turn` holds them until the turn
# ahead ends. "Picking this up" made a follow-up sent mid-turn look lost.

def _ahead(*, holder="acedimagi-mbp-cdp", session_id=None):
    return types.SimpleNamespace(claimed_by_id=1, claimed_by=_Runner(holder),
                                 chat_session_id=session_id)


def test_queued_behind_a_busy_session_names_the_box_running_the_previous_message():
    t = _turn(Turn.QUEUED)
    t.chat_session_id = 7
    t.chat_session = types.SimpleNamespace(agent_id=1, agent=types.SimpleNamespace(slug="ace"))
    reach = _reach("live", [_Runner("other-box")])
    reach.behind = _ahead(session_id=7)
    st = ts.derive(t, reach=reach)
    assert st.state == ts.QUEUED_BEHIND
    assert st.behind == "session"
    assert st.runners == ("acedimagi-mbp-cdp",)
    assert st.agent_slug == "ace"
    # It resolves itself: still going, nothing for a person to do.
    assert st.pending and not st.stuck and not st.settled
    assert st.as_dict()["behind"] == "session"


def test_queued_while_its_session_moves_says_transfer():
    """The source is still packing the session's work: no turn is ahead yet, but
    the claim holds the follow-up until the transfer turn starts on the target."""
    reach = _reach("live", [_Runner("cloud-ec2-2")])
    reach.behind = None
    reach.transfer = True
    st = ts.derive(_turn(Turn.QUEUED), reach=reach)
    assert st.state == ts.QUEUED_BEHIND
    assert st.behind == "transfer"
    assert st.runners == ("cloud-ec2-2",)
    assert st.pending and not st.stuck


def test_queued_behind_the_hand_over_turn_says_transfer_not_a_previous_message():
    """A message to an idle chat whose box was shut down waits for canopy's own
    hand-over turn. Nobody sent a message before it, so it must not say so."""
    reach = _reach("live", [_Runner("cloud-ec2-2")])
    reach.behind = _ahead(holder="cloud-ec2-2")
    reach.behind.origin_ref = {"transfer_from": "cloud-ec2-1"}
    st = ts.derive(_turn(Turn.QUEUED), reach=reach)
    assert (st.state, st.behind, st.runners) == (ts.QUEUED_BEHIND, "transfer", ("cloud-ec2-2",))


def test_queued_behind_a_move_that_carries_work_on_is_behind_the_previous_message():
    reach = _reach("live", [_Runner("cloud-ec2-2")])
    reach.behind = _ahead(holder="cloud-ec2-2")
    reach.behind.origin_ref = {"transfer_from": "cloud-ec2-1", "continues_turn": "t1"}
    assert ts.derive(_turn(Turn.QUEUED), reach=reach).behind == "session"


def test_a_live_runner_with_nothing_ahead_is_still_picking_up():
    reach = _reach("live", [_Runner("jj-mbp")])
    reach.behind = None
    st = ts.derive(_turn(Turn.QUEUED), reach=reach)
    assert st.state == ts.PICKING_UP and st.behind is None


def test_an_offline_runner_outranks_the_turn_ahead():
    """Waiting behind a turn resolves itself; waiting on a closed laptop does
    not. The state that needs a person must not be hidden by one that doesn't."""
    reach = _reach("offline", [_Runner("jj-mbp")])
    reach.behind = _ahead()
    st = ts.derive(_turn(Turn.QUEUED), reach=reach)
    assert st.state == ts.WAITING_RUNNER and st.stuck


# -- claimed, and the one state the turn itself gets wrong ---------------------

def test_claimed_is_working_and_names_its_holder():
    st = ts.derive(_turn(Turn.RUNNING, claimed=_Runner("jj-mbp")))
    assert st.state == ts.WORKING
    assert st.claimed_by == "jj-mbp"
    assert not st.stuck


def test_working_carries_when_it_was_taken_and_when_anything_last_came_back():
    """A box that claims a turn and then goes silent must not draw "Thinking…" for as long
    as its lease lives. The facts ride the status; the client says
    "nothing back for 6m" from them."""
    claimed = dt.datetime(2026, 10, 17, 15, 45, tzinfo=dt.timezone.utc)
    t = _turn(Turn.RUNNING, claimed=_Runner("cloud-ec2-2"))
    t.claimed_at = claimed
    st = ts.derive(t)
    assert st.claimed_at == claimed and st.last_progress_at == claimed
    later = claimed + dt.timedelta(minutes=2)
    assert ts.derive(t, progress_at=later).last_progress_at == later


def test_only_a_working_turn_carries_progress():
    t = _turn(Turn.DONE, claimed=_Runner())
    t.claimed_at = dt.datetime(2026, 10, 17, tzinfo=dt.timezone.utc)
    st = ts.derive(t, progress_at=t.claimed_at)
    assert st.claimed_at is None and st.last_progress_at is None


def test_a_dead_holder_outranks_what_the_turn_says():
    """The turn still reads RUNNING — a dead runner cannot say otherwise. This
    is the whole reason the projection is not just `Turn.status`."""
    seen = dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc)
    gone = _Runner("jj-mbp", reachable=False, last_heartbeat_at=seen)
    st = ts.derive(_turn(Turn.RUNNING, claimed=gone))
    assert st.state == ts.PAUSED
    assert st.last_seen_at == seen
    assert st.stuck


def test_needs_human_is_blocked():
    st = ts.derive(_turn(Turn.NEEDS_HUMAN, claimed=_Runner("jj-mbp")))
    assert st.state == ts.BLOCKED
    assert st.stuck


def test_needs_human_on_a_dead_runner_reports_the_dead_runner():
    """Both are true; the actionable one wins. Answering a dialog on a laptop
    that is shut does nothing."""
    gone = _Runner("jj-mbp", reachable=False)
    st = ts.derive(_turn(Turn.NEEDS_HUMAN, claimed=gone))
    assert st.state == ts.PAUSED


# -- a dialog is its own axis --------------------------------------------------

def test_a_pending_menu_does_not_overwrite_working_but_is_reported_beside_it():
    """A turn blocked on a question is RUNNING as far as the turn is concerned.
    Collapsing the two would draw a spinner over an unanswered dialog."""
    st = ts.derive(_turn(Turn.RUNNING, claimed=_Runner()), menu_pending=True)
    assert st.state == ts.WORKING
    assert st.menu_pending
    # A channel that only asks one question still gets the right answer.
    assert st.stuck


# -- terminal ------------------------------------------------------------------

@pytest.mark.parametrize(
    "turn_state,expected",
    [
        (Turn.DONE, ts.DONE),
        (Turn.CANCELLED, ts.CANCELLED),
        (Turn.MISSED, ts.MISSED),
        (Turn.FAILED, ts.FAILED),
        (Turn.LOST, ts.LOST),
    ],
)
def test_terminal_states(turn_state, expected):
    st = ts.derive(_turn(turn_state, claimed=_Runner()))
    assert st.state == expected
    assert st.settled and not st.pending
    assert not st.stuck


def test_a_failure_carries_its_reason_because_failed_alone_says_nothing_actionable():
    # The chat must not say a bare "Could not finish." over this exact note.
    note = ('Your message was not delivered: the emdash session "idm-talk" has unsent '
            'text sitting in its prompt.')
    done = dt.datetime(2026, 9, 26, 22, 7, tzinfo=dt.timezone.utc)
    d = ts.derive(_turn(Turn.FAILED, claimed=_Runner(), result_note=note,
                        finished_at=done)).as_dict()
    assert d["detail"] == note
    assert d["finished_at"] == "2026-09-26T22:07:00+00:00"


def test_a_failure_reason_is_capped_and_blank_is_none():
    st = ts.derive(_turn(Turn.FAILED, result_note="x" * 5000))
    assert len(st.detail) == ts.DETAIL_MAX
    assert ts.derive(_turn(Turn.FAILED, result_note="   ")).detail is None


def test_a_failure_shows_the_runners_reason_not_what_the_agent_was_saying():
    said = "All passing. Next I'm opening the PR.\n\n" + "x" * 400 + "\n\n"
    own = said + "turn ended: cancelled (the adapter's own: canopy sent no cancel; adapter version unknown)"
    assert ts.derive(_turn(Turn.FAILED, result_note=own)).detail == ts.CUT_OFF
    for gone in ("[runner] the turn's process was gone when the runner restarted",
                 "[runner] the turn's process (pid 71) is gone and its relay (pid 70) left no exit status — x"):
        assert ts.derive(_turn(Turn.FAILED, result_note=gone)).detail == ts.CUT_OFF
    refused = ts.derive(_turn(Turn.FAILED, result_note=said + "turn ended: refusal (x)"))
    assert refused.detail == "turn ended: refusal (x)"


def test_only_a_failure_carries_a_detail():
    # A done turn's note is its summary, not an error — never render it as one.
    st = ts.derive(_turn(Turn.DONE, claimed=_Runner(), result_note="chat reply bridged"))
    assert st.detail is None


def test_a_live_turn_has_no_finished_at():
    stale = dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc)
    st = ts.derive(_turn(Turn.RUNNING, claimed=_Runner(), finished_at=stale))
    assert st.finished_at is None


# -- the rescue offer ----------------------------------------------------------

def test_a_cloud_runner_rides_along_when_one_could_help():
    cloud = _Runner("cloud-1", rid="abc")
    st = ts.derive(_turn(Turn.QUEUED), reach=_reach("offline", [_Runner()]), cloud=cloud)
    assert st.cloud_runner == "cloud-1"
    # The id travels because acting on the offer needs one.
    assert st.cloud_runner_id == "abc"


def test_no_cloud_runner_is_not_an_error_it_is_just_no_offer():
    st = ts.derive(_turn(Turn.QUEUED), reach=_reach("offline", [_Runner()]))
    assert st.cloud_runner is None and st.cloud_runner_id is None


# -- the wire form -------------------------------------------------------------

def test_as_dict_is_flat_json_native_and_carries_the_derived_questions():
    seen = dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc)
    gone = _Runner("jj-mbp", reachable=False, last_heartbeat_at=seen)
    d = ts.derive(_turn(Turn.RUNNING, claimed=gone), cloud=_Runner("cloud-1", rid="x")).as_dict()
    assert d == {
        "state": "paused",
        "agent_slug": None,
        "runners": ["jj-mbp"],
        "claimed_by": "jj-mbp",
        "pinned": False,
        "cloud_runner": "cloud-1",
        "cloud_runner_id": "x",
        "last_seen_at": "2026-09-20T12:00:00+00:00",
        "menu_pending": False,
        "detail": None,
        "finished_at": None,
        # Derived, not re-derived by four clients that could disagree.
        "requires": [],
        "behind": None,
        "parked": False,
        "held_until": None,
        "claimed_at": None,
        "last_progress_at": None,
        "midturn": False,
        "midturn_blocked": None,
        "setting_up": False,
        "full": None,
        "full_cap": None,
        "queued_at": None,
        "settled": False,
        "stuck": True,
    }


def test_state_sets_partition_every_state():
    """A new state added to the module must be classified, or a client asking
    'is this still going' silently answers no for it."""
    all_states = {
        ts.PICKING_UP, ts.QUEUED_BEHIND, ts.WAITING_RUNNER, ts.SIGNED_OUT, ts.UNROUTED, ts.WORKING,
        ts.BLOCKED,
        ts.PAUSED, ts.DONE, ts.CANCELLED, ts.MISSED, ts.FAILED, ts.LOST,
    }
    assert ts.PENDING | ts.TERMINAL == all_states
    assert not (ts.PENDING & ts.TERMINAL)
    assert ts.STUCK <= ts.PENDING


# -- a queued turn says what its conversation requires of the box --------------

def _sensitive_turn(status=Turn.QUEUED):
    t = _turn(status, agent_slug="ace")
    t.chat_session_id = 1
    t.chat_session = types.SimpleNamespace(
        agent_id=1, agent=types.SimpleNamespace(slug="ace"),
        metadata={"runner_requirements": ["sensitive_data"]})
    return t


def test_a_queued_sensitive_turn_carries_its_requirement_when_it_is_the_blocker():
    st = ts.derive(_sensitive_turn(), reach=_reach("unrouted", blocked_by_requirements=True))
    assert st.requires == ("sensitive_data",)
    assert st.as_dict()["requires"] == ["sensitive_data"]


def test_a_queued_sensitive_turn_blocked_by_something_else_does_not_blame_sensitive():
    # e.g. the sensitive-data box exists but cannot confine a caller's turn: the fix is the
    # runner's update, not a sensitive-data declaration.
    st = ts.derive(_sensitive_turn(), reach=_reach("unrouted"))
    assert st.requires == ()


def test_a_turn_without_one_carries_none():
    st = ts.derive(_turn(Turn.QUEUED), reach=_reach("unrouted"))
    assert st.as_dict()["requires"] == []


def test_a_settled_turn_does_not_carry_it():
    assert ts.derive(_sensitive_turn(Turn.DONE)).requires == ()


def test_picking_up_on_a_restarting_runner_says_so():
    restarting = _Runner("cloud-1")
    restarting.setting_up = "restarting"
    assert ts.derive(_turn(Turn.QUEUED), reach=_reach("live", [restarting])).setting_up is True
    # Another runner could take it now, so nobody is waiting on the restart.
    st = ts.derive(_turn(Turn.QUEUED), reach=_reach("live", [restarting, _Runner("jj-mbp")]))
    assert st.state == ts.PICKING_UP and st.setting_up is False
    assert st.as_dict()["setting_up"] is False
