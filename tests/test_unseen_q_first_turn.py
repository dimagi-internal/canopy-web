"""`unseen_q` asks a cloud-held session's first claimed turn ONE question
(`staleness.cloud_finished_by_first_turn`) instead of one subquery per leg — the legs
`open_reason` still names one by one (`_predicates(legs=True)`). The two spellings
must give the same answer for every shape of first turn, or the list and the open
reason drift apart. Also the cost that made it worth a second spelling: the list's
query asks the first turn once, not nine times."""
from __future__ import annotations

import itertools
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import staleness
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.harness.models import Runner, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db

ORIGINS = (Turn.ORIGIN_CANOPY_WEB_CHAT, Turn.ORIGIN_EMAIL, Turn.ORIGIN_CANOPY_SCHEDULER)
#: Who started the first turn: a person, an agent by kind, an agent's own login, canopy.
STARTERS = ("person", "agent", "agent_login", "system")


@pytest.fixture
def world():
    jj = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    bot = get_user_model().objects.create_user(username="bot", email="bot@dimagi-ai.com")
    agent = Agent.objects.create(slug="a0", name="A0", workspace=ws, owner=jj, user=bot)
    cloud = Runner.objects.create(name="cloud", kind=Runner.CLOUD, host="cloud", owner=jj, workspace=ws,
                                  status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    return {"jj": jj, "bot": bot, "ws": ws, "agent": agent, "cloud": cloud}


def _first_turn(world, s, *, mode, origin, starter, for_a_person, old):
    how = {"person": {"initiator_kind": "user", "initiator_user": world["jj"]},
           "agent": {"initiator_kind": "agent"},
           "agent_login": {"initiator_kind": "user", "initiator_user": world["bot"]},
           "system": {"initiator_kind": "system"}}[starter]
    when = timezone.now() - timezone.timedelta(days=3 if old else 0)
    t = Turn.objects.create(
        chat_session=s, origin=origin, prompt="hi", idempotency_key=uuid.uuid4().hex, status=Turn.DONE,
        claimed_by=world["cloud"], claimed_at=when, finished_at=when, turn_mode=mode,
        origin_ref={"on_behalf_of": {"user_id": world["jj"].pk}} if for_a_person else {}, **how)
    Turn.objects.filter(pk=t.pk).update(created_at=when)


def test_one_question_of_the_first_turn_answers_as_the_legs_do(world):
    shapes = list(itertools.product(("auto", "manual"), ORIGINS, STARTERS, (False, True), (False, True),
                                    (False, True)))
    for i, (mode, origin, starter, for_a_person, slack, old) in enumerate(shapes):
        s = Session.objects.create(workspace=world["ws"], agent=world["agent"], created_by=world["jj"],
                                   title=f"s{i}", metadata={"slack_thread": {"ts": "1"}} if slack else {})
        RunnerBinding.objects.create(session=s, runner=world["cloud"], session_key=f"k{i}")
        _first_turn(world, s, mode=mode, origin=origin, starter=starter, for_a_person=for_a_person, old=old)
    # No claimed turn at all, and one only queued: neither has a first turn to ask.
    for i, status in enumerate((None, Turn.QUEUED)):
        s = Session.objects.create(workspace=world["ws"], agent=world["agent"], title=f"none{i}")
        RunnerBinding.objects.create(session=s, runner=world["cloud"], session_key=f"none{i}")
        if status:
            Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="hi",
                                idempotency_key=uuid.uuid4().hex, status=status)

    p = staleness._predicates(legs=True)
    one = set(Session.objects.filter(staleness.cloud_finished_by_first_turn(timezone.now() - staleness.CLOUD_CHAT_IDLE))
              .values_list("pk", flat=True))
    legs = set(Session.objects.filter(p.cloud_finished_by_legs).values_list("pk", flat=True))
    assert one == legs
    # Both answers are exercised: some sessions are finished by their first turn, some are not.
    assert 0 < len(one) < Session.objects.count()


def test_the_open_list_asks_the_first_turn_once(world):
    """Asked leg by leg, `state=active` carried 18 subqueries (each first-turn leg its own,
    ordered and limited again) and the list compiled all of it once per organisation per read;
    asked once, it carries 7: the first turn, inside it the agent-login check, the idle
    check and the person-since check (a run that started on its own and a person has since
    written in stays open like their conversation), the in-flight check, and the transfer
    and cloud-holder checks."""
    sql = str(staleness.active(Session.objects.all()).query)
    assert sql.count("SELECT") - 1 <= 7, sql
