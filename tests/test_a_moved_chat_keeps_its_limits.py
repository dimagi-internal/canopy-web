"""A chat that is moved or carried on after a cut keeps the review and the role its work had: canopy's own turn in
between hides neither."""
import pytest
from django.utils import timezone

from apps.canopy_sessions import carry_on, handoff, person_wrote, placement
from apps.canopy_sessions.models import RunnerBinding, Session, SessionHandoff
from apps.harness import act_as, turn_mode
from apps.harness import initiator as who
from apps.harness.models import Runner, Turn
from tests.access_helpers import editors_run
from tests.fixtures.turns import asked_turn, box_login

from .test_act_as_you_on_canopy import _approve, _ask, _chat_turn, w  # noqa: F401

pytestmark = pytest.mark.django_db
HELD = turn_mode.HELD_TO
LIMITS = {who.WRITTEN_BY: {"name": "Eva", "agent": "eva"}, HELD: "earlier", "acts_as": "editor"}


@pytest.fixture
def x(w, settings):  # noqa: F811
    settings.CHAT_STUB_EXECUTOR = False
    w["hal"].turn_mode = "auto"
    w["hal"].save()
    editors_run(w["hal"])
    w["s"] = Session.objects.create(workspace=w["ws"], agent=w["hal"], status=Session.ACTIVE, created_by=w["jj"])
    RunnerBinding.objects.create(session=w["s"], runner=w["box"], session_key="k", thread_key=str(w["s"].pk))
    w["b2"] = Runner.objects.create(
        name="box-2", kind=Runner.CLOUD, owner=w["jj"], workspace=w["ws"], host="box-2", status=Runner.ONLINE,
        capabilities={"sessions": True, "claude_code": True}, last_heartbeat_at=timezone.now())
    return w


def _ended(turn, status=Turn.DONE, **changes):
    Turn.objects.filter(pk=turn.pk).update(status=status, finished_at=timezone.now(), **changes)
    turn.refresh_from_db()
    return turn


def _run(x, ref=None, **changes):
    return _ended(_chat_turn(x, x["s"]), origin_ref=ref or {}, **changes)


def _moving(x, cut=None, via="cap_pause"):
    session = Session.objects.get(pk=x["s"].pk)
    placement.transfer_session(
        session=session, placement=str(x["b2"].pk), brief="go on", user=x["jj"], cut_off=cut is not None, cut_off_turn=cut,
        initiator=who.for_user(x["jj"], via=via, assurance="" if cut else "session"))
    return SessionHandoff.objects.get(session=session)


def _moved(h):
    h.refresh_from_db()
    return h.turn or handoff.settle(h).turn


@pytest.mark.parametrize("moved", [False, True])
def test_an_approval_after_a_move_is_followed_up_in_the_persons_lowered_role(x, moved, django_capture_on_commit_callbacks):
    first = _chat_turn(x, x["s"])
    asked = _ask(box_login(x, first), scope="read").json()["id"]
    _ended(first)
    _run(x, {"acts_as": "editor"}, turn_mode="manual")
    if moved:
        _ended(_moved(_moving(x, via="transfer")), turn_mode="auto")
    with django_capture_on_commit_callbacks(execute=True):
        assert _approve(x, asked, "read").status_code == 200
    follow_up = Turn.objects.get(initiator_via="act_as_approved")
    assert follow_up.origin_ref["acts_as"] == "editor"
    assert turn_mode.for_turn(follow_up, fresh=True).mode == turn_mode.MANUAL


@pytest.mark.parametrize("how", ["here", "moved"])
def test_an_agents_reviewed_run_is_carried_on_under_review(x, how):
    cut = asked_turn(x["jj"], agent=x["hal"], prompt="mail them all", initiator_assurance="session", origin=Turn.ORIGIN_API,
                     status=Turn.RUNNING, claimed_by=x["box"], canopy_session=x["s"], session_key="k",
                     requested_turn_mode="manual", requested_turn_mode_by=x["jj"])
    _ended(cut, Turn.FAILED, turn_mode="manual")
    turn = carry_on.after_cut_off(x["s"], cut, ref={}) if how == "here" else _moved(_moving(x, cut))
    assert turn_mode.for_turn(turn, fresh=True).mode == turn_mode.MANUAL


def test_a_carry_on_called_off_before_the_move_reports_within_the_same_limits(x):
    h = _moving(x, _run(x, LIMITS, status=Turn.FAILED))
    assert h.turn_id is None and person_wrote.stop_carry_on(x["s"]) == 1
    turn = _moved(h)
    assert (turn.origin_ref["acts_as"], turn.origin_ref[HELD]) == ("editor", "earlier")
    assert not act_as.attended_by(turn, x["jj"], live=False)


def test_a_role_that_may_no_longer_use_the_agent_still_gets_its_report_under_review(x):
    turn = _moved(_moving(x, _run(x, {**LIMITS, "acts_as": "viewer"}, status=Turn.FAILED)))
    assert turn.status == Turn.QUEUED and turn.origin_ref[HELD] == "earlier"
    assert turn_mode.for_turn(turn, fresh=True).mode == turn_mode.MANUAL
