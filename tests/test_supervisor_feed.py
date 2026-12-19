"""The supervisor feed and the pushes agree, because they ask one rule.

`apps/canopy_sessions/feed.py` decides whether a session is on a person's feed;
the session list stamps it as `feed_status` and every session push sends only
to someone it is on the feed for. Pinned against the case that motivated it
: a colleague's laptop session must not show on
another person's feed or buzz their phone when it is the colleague's to answer.
"""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import feed
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.harness.models import Runner
from apps.push import services as push_services
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db

MENU = {
    "question": "Proceed?",
    "options": [{"number": 1, "label": "Yes"}, {"number": 2, "label": "No"}],
    "source": "transcript",
}


def _user(name):
    return User.objects.create_user(name, f"{name}@dimagi.com", "pw")


@pytest.fixture()
def fleet():
    """jj owns the workspace (so he is an ownerless agent's audience); sarvesh
    is an editor with his own laptop runner."""
    jj, sarvesh = _user("jj"), _user("sarvesh")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj)
    WorkspaceMembership.objects.create(user=jj, workspace=ws, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(user=sarvesh, workspace=ws, role=WorkspaceMembership.EDITOR)
    agent = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=None)
    runners = {
        u.username: Runner.objects.create(
            name=f"{u.username}-mbp", kind=Runner.EMDASH, host=f"{u.username}-mac", owner=u,
            workspace=ws, status=Runner.ONLINE, last_heartbeat_at=timezone.now(),
        )
        for u in (jj, sarvesh)
    }
    return {"jj": jj, "sarvesh": sarvesh, "ws": ws, "agent": agent, "runners": runners}


def _blocked_session(fleet, *, on, created_by=None, key="spark"):
    """A session blocked on a dialog — waiting on somebody — on `on`'s runner."""
    session = Session.objects.create(
        workspace=fleet["ws"], agent=fleet["agent"], title=key, created_by=created_by,
        origin=Session.ORIGIN_RUNNER if created_by is None else Session.ORIGIN_WEB,
    )
    RunnerBinding.objects.create(
        session=session, runner=fleet["runners"][on], session_key=key,
        live_seen_at=timezone.now(), pending_question=MENU,
    )
    return Session.objects.select_related("runner_binding__runner").get(pk=session.pk)


def _feed_status(user, session) -> str:
    c = Client()
    c.force_login(user)
    rows = c.get("/api/canopy-sessions/?reply=true").json()
    return next((r["feed_status"] for r in rows if r["id"] == str(session.id)), None)


def _pushed_to(monkeypatch, session) -> list[str]:
    sent = []
    monkeypatch.setattr(push_services, "send_to_user", lambda user, **kw: sent.append(user.username) or 1)
    push_services.notify_session_question(session, MENU)
    return sent


def test_a_colleagues_runner_session_is_on_their_feed_not_yours(fleet, monkeypatch):
    session = _blocked_session(fleet, on="sarvesh")
    assert _feed_status(fleet["jj"], session) == feed.NOT_YOURS
    assert _feed_status(fleet["sarvesh"], session) == feed.WAITING
    # The push skips jj (a workspace owner, so the ownerless agent's audience)
    # and reaches the person whose feed it is on.
    assert _pushed_to(monkeypatch, session) == ["sarvesh"]


def test_a_chat_you_started_stays_yours_whatever_runner_took_it(fleet, monkeypatch):
    session = _blocked_session(fleet, on="sarvesh", created_by=fleet["jj"], key="mine")
    assert _feed_status(fleet["jj"], session) == feed.WAITING
    assert _pushed_to(monkeypatch, session) == ["jj"]


def test_a_session_on_your_own_runner_is_yours(fleet, monkeypatch):
    session = _blocked_session(fleet, on="jj")
    assert _feed_status(fleet["jj"], session) == feed.WAITING
    assert _pushed_to(monkeypatch, session) == ["jj"]


def test_a_paused_runner_parks_it_and_nobody_is_pushed(fleet, monkeypatch):
    runner = fleet["runners"]["jj"]
    runner.paused = True
    runner.save(update_fields=["paused"])
    session = _blocked_session(fleet, on="jj")
    assert _feed_status(fleet["jj"], session) == feed.PARKED
    assert _pushed_to(monkeypatch, session) == []


def test_an_agents_own_auto_run_is_held_and_nobody_is_pushed(fleet, monkeypatch):
    session = _blocked_session(fleet, on="jj")
    monkeypatch.setattr(feed, "driving_turn", lambda s: ("auto", "canopy_scheduler", False))
    assert _pushed_to(monkeypatch, session) == []
    assert feed.ran_on_its_own(session)
    assert feed.held(fleet["jj"], session, auto=True) == feed.AUTO
    # A chat you are having stays yours even when its turn ran auto.
    monkeypatch.setattr(feed, "driving_turn", lambda s: ("auto", "canopy_web_chat", False))
    assert not feed.ran_on_its_own(session)
    assert feed.held(fleet["jj"], session, auto=False) == ""
    # ...unless an agent started it: then it ran on its own whatever the channel.
    monkeypatch.setattr(feed, "driving_turn", lambda s: ("auto", "canopy_web_chat", True))
    assert feed.ran_on_its_own(session)


def test_a_slack_thread_is_a_persons_conversation_not_an_auto_run(fleet, monkeypatch):
    """The feed and the cloud retire rule share one `ran_on_its_own`
    (`staleness`): a Slack thread is a conversation, like a web chat."""
    session = _blocked_session(fleet, on="jj")
    monkeypatch.setattr(feed, "driving_turn", lambda s: ("auto", "slack", False))
    assert feed.ran_on_its_own(session)
    session.metadata = {**(session.metadata or {}), "slack_thread": {"channel": "C1", "ts": "1"}}
    assert not feed.ran_on_its_own(session)


def test_not_waiting_is_on_nobodys_feed(fleet):
    session = _blocked_session(fleet, on="jj")
    RunnerBinding.objects.filter(session=session).update(pending_question=None)
    assert _feed_status(fleet["jj"], session) == ""


def test_an_agents_cloud_session_is_on_its_owners_feed(fleet, monkeypatch):
    """Nobody sits at a cloud box, so a manual session an agent opened there — a
    dispatch waiting for approval — is the agent owner's;
    it is not NOT_YOURS for everyone, reaching no one's feed."""
    agent = fleet["agent"]
    agent.owner = fleet["jj"]
    agent.save(update_fields=["owner"])
    fleet["runners"]["cloud"] = Runner.objects.create(
        name="cloud-ec2-2", kind=Runner.CLOUD, host="ec2", owner=fleet["sarvesh"],
        workspace=fleet["ws"], status=Runner.ONLINE, last_heartbeat_at=timezone.now(),
    )
    session = _blocked_session(fleet, on="cloud", key="dispatch")
    monkeypatch.setattr(feed, "driving_turn", lambda s: ("manual", "api", False))
    assert _feed_status(fleet["jj"], session) == feed.WAITING
    assert _pushed_to(monkeypatch, session) == ["jj"]


def test_every_session_row_carries_its_turn_mode(fleet):
    """The sessions list labels each card with its mode, not only the feed."""
    from apps.harness.models import Turn

    session = _blocked_session(fleet, on="jj")
    Turn.objects.create(agent=fleet["agent"], origin="canopy_scheduler", idempotency_key="t1",
                        status=Turn.DONE, session_key="spark", turn_mode="auto",
                        claimed_by=fleet["runners"]["jj"])
    c = Client()
    c.force_login(fleet["jj"])
    row = next(r for r in c.get("/api/canopy-sessions/").json() if r["id"] == str(session.id))
    assert row["turn_mode"] == "auto"


# --- "parked" needs evidence -------------------------
#
# The feed said "4 sessions are waiting on haldimagi-mbp-cdp, which is paused"
# about four idle emdash tasks on a box he had paused on purpose: no dialog, not
# running, nothing queued. A session on a paused/offline runner is parked only
# when something is demonstrably held up there — a dialog, or a turn for it that
# is queued or in flight. Idle ones are off the feed; Runners counts them.


def _idle_finished_session(fleet, *, on, key="idle"):
    """The agent had the last word and stopped: no dialog, nothing running."""
    from apps.canopy_sessions.models import Message

    session = Session.objects.create(
        workspace=fleet["ws"], agent=fleet["agent"], title=key, origin=Session.ORIGIN_RUNNER,
    )
    RunnerBinding.objects.create(
        session=session, runner=fleet["runners"][on], session_key=key, live_seen_at=timezone.now(),
    )
    Message.objects.create(session=session, turn_index=10, role=Message.USER, plaintext="go")
    Message.objects.create(session=session, turn_index=11, role=Message.ASSISTANT, plaintext="Done.")
    return Session.objects.select_related("runner_binding__runner").get(pk=session.pk)


def _pause(runner):
    runner.paused = True
    runner.save(update_fields=["paused"])


def test_an_idle_session_on_a_paused_runner_is_not_parked(fleet):
    _pause(fleet["runners"]["jj"])
    session = _idle_finished_session(fleet, on="jj")
    assert _feed_status(fleet["jj"], session) == ""


def test_an_idle_session_on_an_offline_runner_is_not_parked(fleet):
    Runner.objects.filter(pk=fleet["runners"]["jj"].pk).update(status=Runner.DISCONNECTED)
    session = _idle_finished_session(fleet, on="jj")
    assert _feed_status(fleet["jj"], session) == ""


def test_the_same_idle_session_on_a_live_runner_is_on_the_feed(fleet):
    """The evidence rule is about the HOLD only: a finished turn on a box that can
    take the reply is still the person's move."""
    session = _idle_finished_session(fleet, on="jj")
    assert _feed_status(fleet["jj"], session) == feed.WAITING


def test_a_turn_queued_behind_a_paused_runner_parks_the_session(fleet):
    from apps.harness.models import Turn

    _pause(fleet["runners"]["jj"])
    session = _idle_finished_session(fleet, on="jj")
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                        idempotency_key="q1", status=Turn.QUEUED)
    assert _feed_status(fleet["jj"], session) == feed.PARKED


def test_a_finished_turn_is_not_evidence(fleet):
    from apps.harness.models import Turn

    _pause(fleet["runners"]["jj"])
    session = _idle_finished_session(fleet, on="jj")
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                        idempotency_key="d1", status=Turn.DONE)
    assert _feed_status(fleet["jj"], session) == ""


def test_the_runner_list_counts_open_sessions(fleet):
    _pause(fleet["runners"]["jj"])
    _idle_finished_session(fleet, on="jj", key="a")
    _idle_finished_session(fleet, on="jj", key="b")
    gone = _idle_finished_session(fleet, on="jj", key="c")
    RunnerBinding.objects.filter(session=gone).update(
        live_seen_at=timezone.now() - timezone.timedelta(hours=1),
    )
    c = Client()
    c.force_login(fleet["jj"])
    rows = {r["name"]: r for r in c.get("/api/harness/runners/").json()}
    assert rows["jj-mbp"]["open_sessions"] == 2
    assert rows["sarvesh-mbp"]["open_sessions"] == 0


# Every card on the feed is one you can answer and close. A chat a colleague
# started on your runner, or a contact's conversation with an agent you run, is
# theirs to answer: Close and Send would refuse you, so the feed must not show it.

def _waiting_chat(fleet, *, by, on=None, **kw):
    session = Session.objects.create(
        workspace=fleet["ws"], agent=fleet["agent"], title="chat", created_by=by,
        origin=Session.ORIGIN_WEB, **kw,
    )
    if on is not None:
        RunnerBinding.objects.create(
            session=session, runner=fleet["runners"][on], session_key=str(session.pk),
            live_seen_at=timezone.now(), pending_question=MENU,
        )
    return Session.objects.select_related("runner_binding__runner").get(pk=session.pk)


def _lets_jj_read(fleet, session):
    """jj sees the colleague's chat (here as its viewer), but may not act in it."""
    from apps.canopy_sessions.models import SessionParticipant

    SessionParticipant.objects.create(session=session, user=fleet["jj"], role=SessionParticipant.VIEWER)


def test_a_colleagues_chat_on_your_runner_is_theirs_not_yours(fleet, monkeypatch):
    session = _waiting_chat(fleet, by=fleet["sarvesh"], on="jj")
    _lets_jj_read(fleet, session)
    assert _feed_status(fleet["jj"], session) == feed.NOT_YOURS
    assert _feed_status(fleet["sarvesh"], session) == feed.WAITING
    assert _pushed_to(monkeypatch, session) == ["sarvesh"]


def test_a_colleagues_chat_with_no_runner_is_theirs_not_yours(fleet):
    session = _waiting_chat(fleet, by=fleet["sarvesh"])
    RunnerBinding.objects.create(session=session, session_key="unbound", pending_question=MENU)
    _lets_jj_read(fleet, session)
    assert _feed_status(fleet["jj"], session) == feed.NOT_YOURS
    assert _feed_status(fleet["sarvesh"], session) == feed.WAITING


def test_every_card_on_the_feed_can_be_closed(fleet):
    from apps.contacts.models import Contact

    contact = Contact.objects.create(workspace=fleet["ws"], email="worker@else.org")
    for by, kw in ((fleet["sarvesh"], {}), (None, {"contact": contact}), (fleet["jj"], {})):
        s = _waiting_chat(fleet, by=by, **kw)
        RunnerBinding.objects.create(session=s, session_key=f"k{s.pk}", pending_question=MENU)
        if by is not fleet["jj"]:
            _lets_jj_read(fleet, s)
    _blocked_session(fleet, on="jj", key="discovered")
    c = Client()
    c.force_login(fleet["jj"])
    cards = [r for r in c.get("/api/canopy-sessions/?reply=true").json() if r["feed_status"] == feed.WAITING]
    assert len(cards) == 2   # the chat jj started, and the session discovered on jj's box
    for card in cards:
        resp = c.post(f"/api/canopy-sessions/{card['id']}/close")
        assert resp.status_code == 200 and resp.json()["ok"], resp.content


def _row(user, session) -> dict:
    c = Client()
    c.force_login(user)
    rows = c.get("/api/canopy-sessions/?reply=true").json()
    return next(r for r in rows if r["id"] == str(session.id))


def test_a_send_blocked_by_unsent_prompt_text_is_flagged_for_the_card(fleet):
    """The runner posts a `collision` status, then fails the turn undelivered: the
    feed row says so, and only then does the card offer "Discard it and send"."""
    from apps.harness.models import Turn, TurnEvent

    session = _idle_finished_session(fleet, on="jj")
    assert _row(fleet["jj"], session)["prompt_blocked"] is False
    turn = Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                               idempotency_key="c1", status=Turn.FAILED,
                               result_note="Your message was not delivered: …")
    TurnEvent.objects.create(turn=turn, seq=1, kind="status",
                             payload={"status": "collision", "task": "spark", "choice": "new"})
    assert _row(fleet["jj"], session)["prompt_blocked"] is True


def test_a_later_turn_clears_the_blocked_flag(fleet):
    from apps.harness.models import Turn, TurnEvent

    session = _idle_finished_session(fleet, on="jj")
    old = Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                              idempotency_key="c1", status=Turn.FAILED)
    TurnEvent.objects.create(turn=old, seq=1, kind="status", payload={"status": "collision"})
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                        idempotency_key="c2", status=Turn.DONE)
    assert _row(fleet["jj"], session)["prompt_blocked"] is False
