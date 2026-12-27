"""A child that told its parent it is blocked stays open until somebody answers (canopy_sessions/blocked.py).

On 26 December 2026 a managed child reported itself blocked, then closed its turn with a summary. canopy relayed the
summary as the end of the work and closed the session, and its machine was replaced with the only copy of the code.
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from django.utils import timezone

from apps.canopy_sessions import attention_blocked, blocked, child_signals, housekeeping, judging, lineage_api, ownership, reaper
from apps.canopy_sessions.models import Session
from apps.harness.models import Turn
from tests.token_helpers import pat_client

from .fixtures.session_ownership import _dispatched_turn, _managed_child, _reports_in_parent, w  # noqa: F401
from .test_managed_child_signals import _bind, _child_turn, _reply
from .test_managed_reports_back import _closeout, _end, _report

pytestmark = pytest.mark.django_db
_WORLD = w

#: What the agent said as it closed that turn, with every name, address and id taken out.
CLOSING_WORDS = """Mail for Acme is built and passes its tests on this machine, but it is not live. Nothing is pushed, merged or deployed, and no mail was sent.

**What's needed from Sam:** this request came through another agent's access, and canopy doesn't let me push or deploy on that. To ship it, Sam needs to write this in session `0a1b2c3d`, or in a new turn with me:

> Ship the Acme mail: push, merge and deploy it. The code is in /home/runner/.hal/held/ACME-1 on runner box-1.

That folder is the only lasting copy, so the work is lost if the machine is replaced.

**Checks**
- **Passed:** the tests of the four changed parts, the type check, the style check and the build. The whole suite ran once and passed, apart from two tests that already fail on the main branch.
- **Not tested:** a real mail arriving at the address. The mail service only delivers to a live address, so this can be checked after the change is live.
- **Not confirmed:** whether the address should also take mail from people who have no account. I kept it to people who have one, and said so in the notes beside the code.

**Replies to a mail** go to the person who wrote it, and a copy is kept on the product's page. A reply that cannot be delivered shows there as failed, with the reason the mail service gave.

I sent the other agent's session the address to call once this is live, and what the call must carry. It needs nothing else from here until then.

The change adds one table and one setting. Neither does anything until an address is added, so putting it live changes nothing for the products that exist today. Taking it back out is one step, and leaves the table behind, empty.

The board card still says Todo.

✅ Session complete"""


@pytest.fixture(autouse=True)
def _turns_stay_queued(settings):
    settings.CHAT_STUB_EXECUTOR = False


def _blocked_child(w, run_on_commit):
    """The evening itself: a blocked report, a close-out, then the turn's end."""
    child = _managed_child(w)
    turn = _dispatched_turn(child, w)
    _bind(child, w)
    _reply(child, CLOSING_WORDS)
    hal = pat_client(w["hal"].user)
    assert _report(hal, {"turn_id": str(turn.pk), "summary": "May I ship it?", "kind": "blocked"}).status_code == 200
    assert _closeout(w, turn, title="Built the mail, not shipped", summary="Nothing is pushed.").status_code == 201
    _end(turn, run_on_commit)
    child.refresh_from_db()
    return child


def _listed(user):
    return attention_blocked.items(SimpleNamespace(user=user), slugs={"dimagi"})


def _later(child, **ago):
    Turn.objects.filter(canopy_session=child).update(created_at=timezone.now() - dt.timedelta(days=30))
    Session.objects.filter(pk=child.pk).update(blocked_at=timezone.now() - dt.timedelta(**ago))


def test_the_real_closing_words_are_read_as_waiting_on_a_person():
    assert judging.asks_something(CLOSING_WORDS)
    assert "Sam" in judging.asking_line(CLOSING_WORDS) or "push or deploy" in judging.asking_line(CLOSING_WORDS)
    assert not judging.asks_something("Shipped and live.\n\n**What's needed from Sam:** nothing.\n\n✅ Session complete")


def test_a_closing_summary_after_a_blocked_report_does_not_finish_the_work(w, django_capture_on_commit_callbacks):
    child = _blocked_child(w, django_capture_on_commit_callbacks)
    assert child.status == Session.ACTIVE and child.reported_back_at is None
    said = [t.prompt for t in _reports_in_parent(w).order_by("created_at")]
    assert len(said) == 2 and "NOT finished" in said[1] and "The work there is finished" not in said[1]
    # Nor later, whatever its last words are.
    child.messages.all().delete()
    _reply(child, "All done.")
    assert not reaper.reap(session_ids=[child.pk], ignore_ttl=True, now=timezone.now() + dt.timedelta(days=9))
    assert not reaper.orphans(Session.objects.all(), now=timezone.now() + dt.timedelta(days=9)).exists()


def test_a_final_report_sent_before_any_answer_is_not_the_end_and_says_so(w):
    child = _managed_child(w)
    turn = _dispatched_turn(child, w)
    hal = pat_client(w["hal"].user)
    _report(hal, {"turn_id": str(turn.pk), "summary": "May I?", "kind": "blocked"})
    r = _report(hal, {"turn_id": str(turn.pk), "summary": "Closing.", "kind": "final"})
    assert "still counts as blocked" in r.json()["message"]
    child.refresh_from_db()
    assert child.reported_back_at is None and blocked.is_unanswered(child)
    # The question settled itself: the agent says what was decided, and may finish.
    _report(hal, {"turn_id": str(turn.pk), "summary": "The rule allows it.", "kind": "decided"})
    r = _report(hal, {"turn_id": str(turn.pk), "summary": "Done.", "kind": "final"})
    assert "has the outcome" in r.json()["message"]
    child.refresh_from_db()
    assert child.reported_back_at is not None and child.blocked_at is None


def test_an_answer_ends_the_wait_and_canopys_own_news_or_a_move_does_not(w, django_capture_on_commit_callbacks):
    child = _blocked_child(w, django_capture_on_commit_callbacks)
    news = _child_turn(child, Turn.DONE)
    Turn.objects.filter(pk=news.pk).update(initiator_kind="system", initiator_via=child_signals.VIA_IDLE)
    move = _child_turn(child, Turn.DONE)
    Turn.objects.filter(pk=move.pk).update(idempotency_key=f"transfer:{child.pk.hex}")
    assert blocked.is_unanswered(child)
    assert Session.objects.filter(blocked.unanswered_q()).get() == child

    answer = _child_turn(child)
    assert not blocked.is_unanswered(child) and not Session.objects.filter(blocked.unanswered_q()).exists()
    lineage_api.report_back(child, asker=w["jj"], summary="Shipped", kind="final")
    child.messages.all().delete()
    _reply(child, "Shipped and live.")
    _end(answer, django_capture_on_commit_callbacks)
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ARCHIVED, ownership.REAPED)


def test_an_answer_that_came_while_the_turn_still_ran_is_not_taken_for_its_end(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _dispatched_turn(child, w)
    _report(pat_client(w["hal"].user), {"turn_id": str(turn.pk), "summary": "May I?", "kind": "blocked"})
    _child_turn(child, Turn.QUEUED)
    _closeout(w, turn)
    _end(turn, django_capture_on_commit_callbacks)
    child.refresh_from_db()
    assert child.reported_back_at is None and child.status == Session.ACTIVE


def test_the_person_it_waits_for_sees_it_until_it_is_answered(w, django_capture_on_commit_callbacks):
    child = _blocked_child(w, django_capture_on_commit_callbacks)
    assert not _listed(w["jj"])                 # the conversation managing it has it first
    _later(child, hours=2)
    row, = _listed(w["jj"])
    assert row.kind == "session_blocked" and str(child.pk) in row.url and row.state == "asking"
    assert not _listed(w["mate"])               # who can read it, and is not whom it waits for
    _later(child, hours=100)                    # it comes back up while it waits, hidden or not
    assert timezone.now() - _listed(w["jj"])[0].last_activity_at < dt.timedelta(hours=5)
    _child_turn(child, Turn.QUEUED)
    assert not _listed(w["jj"])


def test_with_the_managing_conversation_closed_its_person_sees_it_at_once(w, django_capture_on_commit_callbacks):
    _blocked_child(w, django_capture_on_commit_callbacks)
    Session.objects.filter(pk=w["parent"].pk).update(status=Session.ARCHIVED)
    assert len(_listed(w["jj"])) == 1


def test_marked_its_agents_own_it_stays_open_and_is_still_seen(w, django_capture_on_commit_callbacks):
    child = _blocked_child(w, django_capture_on_commit_callbacks)
    Session.objects.filter(pk=child.pk).update(ownership=ownership.OWN)
    _later(child, hours=100)
    row, = housekeeping.settle(dry_run=False, session_ids=[child.pk])
    assert row.action == housekeeping.SKIPPED and "nobody has answered" in row.why
    assert not housekeeping.close_quiet(dry_run=False, session_ids=[child.pk])
    assert len(_listed(w["jj"])) == 1


def test_with_no_person_behind_it_the_agents_owner_sees_it(w, django_capture_on_commit_callbacks, monkeypatch):
    child = _blocked_child(w, django_capture_on_commit_callbacks)
    _later(child, hours=2)
    monkeypatch.setattr(lineage_api, "report_person", lambda s: None)
    Session.objects.filter(pk=child.pk).update(created_by=w["hal"].user)
    owner = Session.objects.get(pk=child.pk).agent.owner
    assert owner is not None and len(_listed(owner)) == 1
