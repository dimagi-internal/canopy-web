"""A learner that emits findings, a chat for it to read and a run that has read it."""
from __future__ import annotations

from apps.agents.models import Agent
from apps.brain import reading, sources, targets
from apps.brain.models import LearningConsent
from apps.canopy_sessions.models import Message, Session

from .brain_world import aim, brain_world, member, user


def tied_chat(ws, who, title, lines):
    s = Session.objects.create(workspace=ws, created_by=who, origin=Session.ORIGIN_WEB, title=title)
    for i, text in enumerate(lines):
        Message.objects.create(session=s, role=Message.USER, turn_index=i, plaintext=text, author={"user_id": who.pk})
    return sources.for_session(s)


def finding_world():
    """`brain_world` with an operator, a system learner that emits findings, two people who agreed, and a target."""
    out = brain_world()
    out.pop("session").delete()
    ws, owner = out["ws"], out["owner"]
    out["op"] = Agent.objects.create(slug="ada", name="Ada", owner=owner, workspace=ws, user=user("ada_login"))
    member(out["op"].user, ws)
    sys = out["sys"]
    sys.purposes, sys.output_kinds, sys.entry, sys.registered_by, sys.subject_type = (
        ["improve"], ["finding"], "/canopy:brain-learn", owner, "system")
    sys.save()
    sys.operators.set([out["op"]])
    for u in (out["alice"], out["bob"]):
        LearningConsent.objects.create(user=u, classes=["system", "project"])
    out["target"] = aim(sys, ws, by=owner)
    return out


LINES = ["Please deploy the labs branch now", "The deploy failed: “permission denied” on   the ECS role",
         "I'll retry it — with the admin role this time", "ok"]


def start_run(w, *chats):
    for who, title in chats or (("alice", "deploy"),):
        tied_chat(w["ws"], w[who], title, LINES)
    run, why = targets.start(w["target"])
    assert run is not None, why
    page = reading.read_next(run, limit=5)
    return run, [s["source"] for s in page["sources"]]
