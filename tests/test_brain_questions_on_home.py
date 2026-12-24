"""A question from learning reaches the one person it is for, on Home (`apps/brain/attention.py`)."""
from __future__ import annotations

import pytest

from apps.agents.models import Agent
from apps.brain import attention
from apps.brain.models import BrainOutput
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.accounts import logged_in as _as
from tests.fixtures.brain_world import brain_world

ASK = {"confidence": 0.8, "stakes": "low", "route": "owner", "question": "Should Eva stop the daily check? I recommend yes."}


@pytest.fixture()
def w(db):
    out = brain_world()
    out["sys"].registered_by = out["owner"]
    out["sys"].save()
    WorkspaceMembership.objects.filter(user=out["alice"]).update(role=WorkspaceMembership.ADMIN)

    def make(**kw):
        return BrainOutput.objects.create(**{"capability": out["sys"], "kind": "finding", "workspace": out["ws"],
                                             "subject_type": "system", "subject": "acme", "title": "t", "judgment": ASK, **kw})
    out["make"] = make
    return out


def _asked(who):
    got = _as(who).get("/api/me/attention/").json()
    return [r for r in got["now"] + got["quiet"] if r["kind"] == "learning_question"]


def test_the_person_who_set_learning_up_is_asked_and_another_admin_is_not(w):
    o = w["make"]()
    (row,) = _asked(w["owner"])
    assert row["title"] == ASK["question"] and row["state"] == "asking"
    assert row["url"] == f"/w/acme/brain?tab=findings&finding={o.pk}"
    assert _asked(w["alice"]) == [] and _asked(w["bob"]) == []


def test_a_question_about_an_agent_goes_to_its_owner(w):
    eva = Agent.objects.create(slug="eva", name="Eva", workspace=w["ws"], owner=w["alice"])
    w["make"](subject_type="agent", subject=str(eva.pk))
    (row,) = _asked(w["alice"])
    assert row["project"] == "Eva" and _asked(w["owner"]) == []


def test_only_open_questions_in_everyday_words_a_few_at_a_time(w):
    w["make"](status="dismissed")
    w["make"](judgment={**ASK, "route": "act"})
    w["make"](judgment={**ASK, "question": "Should the runner drop its DPoP proof?"})
    assert _asked(w["owner"]) == []
    for _ in range(attention.SHOWN + 2):
        w["make"]()
    assert len(_asked(w["owner"])) == attention.SHOWN
