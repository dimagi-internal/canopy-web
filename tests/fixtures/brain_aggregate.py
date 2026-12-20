"""A world for the `aggregate` learning class: six consenting people in one workspace, each with one session a
patterns run read, and the emit those tests make."""
from __future__ import annotations

from apps.brain import emit, registry, sources
from apps.brain.models import AGGREGATE, BrainRun, LearningConsent
from apps.canopy_sessions.models import Message, Session
from tests.fixtures.brain_world import brain_world, member, user

LINE = "the runner lost its delegated github token halfway through the deploy and the merge never landed"


def aggregate_world():
    """Six consenting people in one workspace, each with one session a patterns run read."""
    out = brain_world()
    out["people"] = [user(f"p{i}") for i in range(6)]
    for i, p in enumerate(out["people"]):
        p.first_name = ["Ngozi", "Tariq", "Mireille", "Kofi", "Sunita", "Bartholomew"][i]
        p.save()
        member(p, out["ws"])
        LearningConsent.objects.create(user=p, classes=[AGGREGATE])
    out["cap"] = registry.register(slug="patterns", name="Patterns", purpose_class=AGGREGATE, purposes=["improve"],
                                   output_kinds=["pattern"], enabled=True, registered_by=out["owner"])
    out["run"] = BrainRun.objects.create(capability=out["cap"], subject_type="system", subject="acme",
                                         purpose="improve", scope="acme")
    out["sources"] = []
    for i, p in enumerate(out["people"]):
        s = Session.objects.create(workspace=out["ws"], created_by=p, origin=Session.ORIGIN_WEB, title=f"deploy {i}")
        Message.objects.create(session=s, role=Message.USER, turn_index=0, plaintext=f"{LINE} ({i})",
                               author={"user_id": p.pk})
        src = sources.for_session(s)
        out["run"].reads.create(source=src)
        out["sources"].append(src)
    return out


def emit_pattern(w, *, body=None, title="Deploys stall when a delegated token lapses", n=6):
    ids = [s.pk for s in w["sources"][:n]]
    return emit.emit(w["run"], kind="pattern", title=title, source_ids=ids,
                     body=body or {"pattern": "Deploys stall when the GitHub credential an agent borrows expires "
                                              "mid-run, and nobody is told until a person asks.",
                                   "type": "failure"})

