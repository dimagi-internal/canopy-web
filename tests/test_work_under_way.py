"""An investigation's prompt names the agent's other running work on the same code
(`apps/canopy_sessions/work_under_way.py`), so two turns do not fix one fault twice."""
from __future__ import annotations

import uuid

import pytest
from django.utils import timezone

from apps.agents.models import Agent, AgentProject, AgentTask
from apps.canopy_sessions import work_under_way
from apps.canopy_sessions.models import BRAIN_RUN_METADATA_KEY, Session
from apps.harness import auto_debug, services
from apps.harness import initiator as who
from apps.harness.models import FailureInvestigation, Runner, Turn
from apps.products import problem_work
from apps.products.models import Product
from apps.workspaces.testing import a_user, a_workspace
from tests.fixtures.repair_agent import looks_into_failures

pytestmark = pytest.mark.django_db

ACTIVITY = {"repos": ["shop"], "branches": ["fix-for-pat-smith"], "cwd": "/Users/pat/shop",
            "prs": [{"repo": "acme/shop", "number": 3836, "url": "https://github.com/acme/shop/pull/3836",
                     "actions": ["created"]},
                    {"repo": "acme/shop", "number": 3830, "url": "", "actions": ["created", "merge"]},
                    {"repo": "acme/other", "number": 9, "url": "", "actions": ["created"]}]}


@pytest.fixture
def w():
    ws = a_workspace()
    ada = looks_into_failures(Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=a_user(),
                               repo_url="https://github.com/acme/ada-agent"))
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=a_user(),
                               repo_url="https://github.com/acme/hal-agent")
    box = Runner.objects.create(name="box", kind=Runner.CLOUD, owner=a_user(), workspace=ws, status=Runner.ONLINE,
                                last_heartbeat_at=timezone.now())
    return {"ws": ws, "ada": ada, "hal": hal, "box": box}


def _working(w, agent, *, activity=ACTIVITY, status=Turn.RUNNING, metadata=None, **turn):
    from apps.canopy_sessions import activity as act

    chat = Session.objects.create(agent=agent, workspace=w["ws"], title="Why is Pat Smith's cart empty", created_by=a_user(),
                                  activity=activity, activity_keys=act.index_keys(activity), metadata=metadata or {})
    now = timezone.now()
    return Turn.objects.create(**{**dict(chat_session=chat, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="private words",
                                         status=status, claimed_by=w["box"], claimed_at=now, started_at=now,
                                         idempotency_key=uuid.uuid4().hex), **turn})


def _said(w, repos=("shop",), **kw):
    return "\n".join(work_under_way.prompt_lines(w["ada"], repos, **kw))


def test_a_running_turn_of_the_agent_on_that_code_is_named_with_its_pull_requests(w):
    turn = _working(w, w["ada"])
    said = _said(w)
    assert str(turn.pk) in said and str(turn.chat_session_id) in said
    assert "acme/shop#3836 (opened)" in said and "acme/shop#3830 (opened, merged or queued to merge)" in said
    assert "acme/other" not in said
    for private in ("Pat Smith", "private words", "fix-for-pat", "/Users/pat"):
        assert private not in said


def test_only_the_agents_own_running_unsealed_work_on_that_code_is_named(w):
    _working(w, w["hal"])                                                       # another agent's
    _working(w, w["ada"], status=Turn.DONE)                                     # over
    _working(w, w["ada"], activity={"repos": ["other"]})                        # other code
    _working(w, w["ada"], metadata={"runner_requirements": ["sensitive_data"]})
    _working(w, w["ada"], metadata={BRAIN_RUN_METADATA_KEY: "1"})
    assert "- turn " not in _said(w)


def test_work_from_a_personal_project_is_not_named(w):
    project = AgentProject.objects.create(workspace=w["ws"], name="Mine", visibility=AgentProject.PERSONAL)
    task = AgentTask.objects.create(agent=w["ada"], title="t", project=project)
    _working(w, w["ada"], raised_from_task=task)
    assert "- turn " not in _said(w)


def test_a_running_investigation_is_named_before_it_touched_any_code(w):
    inv = FailureInvestigation.objects.create(workspace=w["ws"], fingerprint="f", first_seen=timezone.now(),
                                              last_seen=timezone.now())
    turn = Turn.objects.create(agent=w["ada"], origin=Turn.ORIGIN_API, prompt="x", status=Turn.RUNNING,
                               idempotency_key="i", claimed_by=w["box"], claimed_at=timezone.now(),
                               origin_ref={"auto_debug": inv.pk}, initiator_kind=who.SYSTEM, initiator_via=auto_debug.VIA)
    said = _said(w, repos=())
    assert str(turn.pk) in said and f"investigation {inv.pk}" in said


def test_a_product_problem_prompt_names_the_work_under_way(w):
    turn = _working(w, w["ada"])
    shop = Product.objects.create(slug="shop", name="Shop", workspace=w["ws"], responder=w["ada"], repos=["shop"])
    at = timezone.now().isoformat()
    problem_work.ingest(shop, {"product": "shop", "report_id": uuid.uuid4().hex, "release": "r1", "problems": [
        {"type": "KeyError", "file": "shop/a.py", "function": "f", "line": 1, "count": 1, "first_at": at, "last_at": at,
         "frames": [{"file": "shop/a.py", "function": "f", "line": 1}]}]})
    prompt = Turn.objects.get(initiator_via=auto_debug.PRODUCT_VIA).prompt
    assert str(turn.pk) in prompt and "acme/shop#3836" in prompt and "Pat Smith" not in prompt
    # A product's log groups are looked up, not guessed from its name: Labs has one for its site and one for its worker.
    assert "describe-log-groups --log-group-name-prefix /ecs/labs-jj-" in prompt and "labs-jj-<product>" not in prompt


def test_a_failed_turns_prompt_names_the_work_under_way(w, settings):
    Product.objects.filter(built_in=True).delete()
    Product.objects.create(slug="canopy", name="Canopy", workspace=w["ws"], built_in=True, repos=["shop"])
    turn = _working(w, w["ada"])
    on_the_agents_repo = _working(w, w["ada"], activity={"repos": ["hal-agent"]})
    failed = Turn.objects.create(agent=w["hal"], origin="slack", idempotency_key="bad", status=Turn.RUNNING,
                                 claimed_by=w["box"], claimed_at=timezone.now(), session_key="c-hal-1")
    services.finish_turn(failed, status=Turn.FAILED, result_note="the box broke")
    prompt = Turn.objects.get(initiator_via=auto_debug.VIA).prompt
    assert str(turn.pk) in prompt and str(on_the_agents_repo.pk) in prompt


def test_a_failure_to_look_never_stops_the_investigation(w, monkeypatch):
    monkeypatch.setattr(work_under_way, "_rows", lambda *a, **k: 1 / 0)
    assert "- turn " not in _said(w)
