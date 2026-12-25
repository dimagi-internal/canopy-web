"""A failure investigation's page (`/w/<ws>/investigations/<id>`), and the links to it.

Read rule: whoever can read one of its sessions sees it (only the sessions they can read;
the rest are counted), as do the people who handle investigations in its workspace and
the person it was handed to. Anyone else, and an id that does not exist, get the same
404. The session page's `delayed` names the same investigation the list row's marker does.
"""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.canopy_sessions import access, faults, feed
from apps.canopy_sessions.models import Session
from apps.harness.models import FailureInvestigation, Turn
from apps.workspaces.models import WorkspaceMembership
from tests import test_session_faults as base
from tests.fixtures.accounts import logged_in as _client

pytestmark = pytest.mark.django_db
world = base.world


def _view(user, inv_id):
    return _client(user).get(f"/api/harness/failure-investigations/{inv_id}/view")


def _investigation(w, *turns, **fields):
    now = timezone.now()
    values = {"fingerprint": f"fp-{turns[0].pk}", "normalized_note": "exit <n>",
              "sample_note": "exit 1 in someone's run", **fields}
    return FailureInvestigation.objects.create(
        workspace=w.ws, first_seen=now, last_seen=now, occurrences=len(turns),
        turn_ids=[str(t.pk) for t in turns], **values)


@pytest.fixture
def failed(world):
    s = base._chat(world)
    s.title = "Ship the release"
    s.save(update_fields=["title"])
    turn = base._turn(world, s, Turn.FAILED, result_note="claude exited 1: out of disk")
    return s, turn, _investigation(world, turn)


def test_a_reader_of_its_session_sees_what_went_wrong_who_has_it_and_their_session(world, failed):
    s, turn, inv = failed
    r = _view(world.mate, inv.pk)
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["kind"] == "failed" and body["status"] == "open"
    assert body["status_words"] == "Ada is investigating it." and body["handled_by"] == "Ada"
    assert body["what_went_wrong"].startswith("A message failed")
    assert body["can_handle"] is False
    (row,) = body["sessions"]
    assert row["id"] == str(s.pk) and row["title"] == "Ship the release" and row["agent"] == "Hal"
    assert row["outcome"] == "failed" and row["recorded"] == "claude exited 1: out of disk"
    assert body["other_sessions"] == 0
    assert "someone's run" not in r.content.decode()   # the investigation's own raw note is the handlers'


def test_someone_who_cannot_read_its_session_gets_the_same_404_as_no_investigation(world, failed):
    _s, _turn, inv = failed
    out = User.objects.create_user("out", "out@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=out, workspace=world.ws, role=WorkspaceMembership.VIEWER)
    assert not access.can_read(out, failed[0])
    hidden, missing = _view(out, inv.pk), _view(out, inv.pk + 999)
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json()["detail"] == missing.json()["detail"]


def test_its_handlers_see_it_and_may_handle_it(world, failed):
    body = _view(world.jj, failed[2].pk).json()
    assert body["can_handle"] is True


def test_the_person_it_was_handed_to_sees_it_and_what_they_were_asked(world, failed):
    _s, _turn, inv = failed
    bo = User.objects.create_user("bo", "bo@dimagi.com", "pw", first_name="Bo")
    FailureInvestigation.objects.filter(pk=inv.pk).update(
        status=FailureInvestigation.ESCALATED, handler=bo, ask="Sign Claude in on jj-laptop",
        found="Its login ran out.")
    body = _view(bo, inv.pk).json()
    assert body["status_words"] == "With Bo." and body["asked_for"] == "Sign Claude in on jj-laptop"
    assert body["yours"] is True and body["found"] == "Its login ran out."
    assert body["with_person"] == "Bo" and body["handled_by"] == "Bo" and body["can_handle"] is True
    assert body["sessions"] == [] and body["other_sessions"] == 1   # handed the fault, not the conversation


def test_what_was_found_is_for_the_person_it_is_with_and_its_handlers(world, failed):
    """A session's reader sees who has it and what was asked, not the investigator's account."""
    FailureInvestigation.objects.filter(pk=failed[2].pk).update(
        status=FailureInvestigation.ESCALATED, handler=world.jj, ask="Restart it", found="Another session broke it.")
    body = _view(world.mate, failed[2].pk).json()
    assert body["found"] == "" and body["yours"] is False and body["asked_for"] == "Restart it"


def test_a_resolved_one_shows_the_investigators_notes_and_nobody_holding_it(world, failed):
    _s, _turn, inv = failed
    FailureInvestigation.objects.filter(pk=inv.pk).update(
        status=FailureInvestigation.RESOLVED, resolved_at=timezone.now(),
        resolution_note="The disk filled with old worktrees; the runner now prunes them.", fix_pr="#12")
    body = _view(world.mate, inv.pk).json()
    assert body["status_words"] == "Fixed." and body["handled_by"] == ""
    assert body["resolution_note"].startswith("The disk filled") and body["fix_pr"] == "#12"


def test_sessions_a_reader_cannot_see_are_counted_never_shown(world, failed):
    s, turn, _inv = failed
    other = Session.objects.create(workspace=world.ws, agent=world.hal, title="Someone else's", created_by=world.jj)
    theirs = base._turn(world, other, Turn.FAILED, result_note="their secret error")
    inv = _investigation(world, turn, theirs, fingerprint="fp-both")
    body = _view(world.mate, inv.pk).json()
    assert [r["id"] for r in body["sessions"]] == [str(s.pk)]
    assert body["other_sessions"] == 1 and body["occurrences"] == 2
    assert "their secret error" not in str(body) and "Someone else's" not in str(body)


def test_a_retry_is_shown_on_its_session(world, failed):
    s, turn, inv = failed
    Turn.objects.filter(pk=turn.pk).update(origin_ref={faults.RETRIED: "retried"}, attempts=2)
    (row,) = _view(world.mate, inv.pk).json()["sessions"]
    assert row["retried"] == "retried" and row["attempts"] == 2


def test_a_stall_says_so_in_words_and_shows_no_error(world):
    s = base._chat(world)
    turn = base._turn(world, s, Turn.DONE, result_note="")
    inv = _investigation(world, turn, normalized_note=f"session-stalled:{s.pk}:{turn.pk}", fingerprint="fp-stall")
    body = _view(world.jj, inv.pk).json()
    assert body["kind"] == "stalled" and "wrote nothing for 30+ minutes" in body["what_went_wrong"]
    assert body["sessions"][0]["recorded"] == ""


def test_the_session_page_and_its_list_row_name_the_same_investigation(world, failed):
    s, turn, inv = failed
    Turn.objects.filter(pk=turn.pk).update(initiator_kind="system")   # an unattended run: the fleet's fault
    detail = world.c.get(f"/api/canopy-sessions/{s.pk}").json()
    row = base._row(world, s)
    assert detail["delayed"] == row["attention"]["delayed"]
    assert detail["delayed"]["investigation_id"] == inv.pk and detail["delayed"]["handled_by"] == "Ada"
    assert feed.move_of(feed.facts_for(s, world.jj))["delayed"]["investigation_id"] == inv.pk
    assert faults.investigation_path(s.workspace_id, inv.pk) == f"/w/w1/investigations/{inv.pk}"


# --- the page is the face of its turn_failure alert -----------------------------------

def _raise_alert(inv):
    from apps.attention import alerts
    from apps.harness.alerts import turn_failure

    return alerts.raise_now(turn_failure.KIND, turn_failure.raise_for(inv))


def test_a_handler_sees_the_alert_its_holder_its_trail_and_the_frameworks_actions(world, failed):
    _s, _turn, inv = failed
    alert = _raise_alert(inv)
    body = _view(world.jj, inv.pk).json()   # jj owns the workspace: handles its investigations
    a = body["alert"]
    assert a["id"] == alert.pk and a["status"] == "open" and a["handler"] == "Ada"
    ids = [x["id"] for x in a["actions"]]
    assert ids == ["turns", "mark_resolved", "dismiss"]   # the link back to this very page is left out
    assert [e["kind"] for e in a["events"]][:2] == ["raised", "assigned"]
    assert a["events"][1]["words"] == "Taken by Ada"


def test_an_action_on_the_page_runs_through_the_alert_framework(world, failed):
    _s, _turn, inv = failed
    alert = _raise_alert(inv)
    r = _client(world.jj).post(f"/api/me/alerts/{alert.pk}/act", {"action": "mark_resolved"},
                               content_type="application/json")
    assert r.status_code == 200, r.content
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.RESOLVED
    a = _view(world.jj, inv.pk).json()["alert"]
    assert a["status"] == "resolved" and a["actions"] == []
    assert [e["kind"] for e in a["events"]][-2:] == ["acted", "resolved"]
    assert a["events"][-1]["who"]   # the handler sees who resolved it


def test_a_session_reader_sees_the_lifecycle_but_not_who_did_what_nor_any_action(world, failed):
    _s, _turn, inv = failed
    _raise_alert(inv)
    a = _view(world.mate, inv.pk).json()["alert"]
    assert a["actions"] == []
    assert a["events"] and all(e["who"] == "" for e in a["events"])


def test_an_investigation_with_no_alert_says_so(world, failed):
    _s, _turn, inv = failed
    assert _view(world.jj, inv.pk).json()["alert"] is None
