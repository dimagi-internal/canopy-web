"""A session that looks at a finding quotes it, and that is not the problem happening again (`brain.reviewing`)."""
from __future__ import annotations

import json

import pytest

from apps.brain import emit, findings, needs, reading, reviewing, sources, targets
from apps.brain.models import BrainOutput, OutputLineage
from apps.canopy_sessions.models import Message, Session
from tests.fixtures.brain_findings import LINES, finding_world, start_run
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
KEY = "deploy:ecs-role"
TOOL = "mcp__plugin_canopy_canopy-web__"
SAID = "The deploy failed: permission denied on the ECS role, says the finding"


@built_once
def w():
    return finding_world()


def _emit(run, *evidence, **kw):
    return emit.emit(run, kind="finding", title="deploys fail on the ECS role", key=kw.pop("key", KEY),
                     source_ids=[s for s, _, _ in evidence], **kw,
                     body={"type": "provision", "evidence": [{"source": s, "index": i, "quote": q}
                                                             for s, i, q in evidence]})


@built_once
def first(w):
    run, [src] = start_run(w)
    out = _emit(run, (src, 1, "permission denied"))
    from apps.brain import runs

    runs.finish(run, ok=True)
    return out


def _session(w, rows, **fields):
    """A chat of bob's: each row a line he typed, or (tool, input, result)."""
    s = Session.objects.create(workspace=w["ws"], created_by=w["bob"], origin=Session.ORIGIN_WEB, title="x", **fields)
    at = 0
    for row in rows:
        if isinstance(row, str):
            Message.objects.create(session=s, role=Message.USER, turn_index=at, plaintext=row,
                                   author={"user_id": w["bob"].pk})
        else:
            name, given, result = row
            Message.objects.create(session=s, role=Message.TOOL_USE, turn_index=at,
                                   content={"id": f"c{at}", "name": name, "input": given})
            at += 1
            Message.objects.create(session=s, role=Message.TOOL_RESULT, turn_index=at, plaintext=result,
                                   content={"tool_use_id": f"c{at - 1}", "is_error": False})
        at += 1
    return sources.for_session(s)


def _run(w):
    run, why = targets.start(w["target"])
    assert run is not None, why
    reading.read_next(run, limit=5)
    return run


def _unchanged(out):
    out.refresh_from_db()
    cited = OutputLineage.objects.filter(output_id=str(out.pk), cited=True).count()
    return out.seen == 1 and len(out.sightings) == 1 and cited == 1 and BrainOutput.objects.count() == 1


def _label(out):
    return findings.breadth_label(out, findings.breadth([out])[out.pk]["sessions"])


def _opened(out):
    return (f"{TOOL}get_output", {"output_id": out.pk, "workspace": "acme"}, "{}")


def _listed(out):
    return (f"{TOOL}list_outputs", {"workspace": "acme"}, json.dumps({"result": [{"id": out.pk, "title": "t"}]}))


@pytest.mark.parametrize("looked", [_opened, _listed])
def test_a_session_that_opened_the_finding_is_not_another_sighting(w, first, looked):
    src = _session(w, ["go through the findings", looked(first), SAID])
    run = _run(w)
    with pytest.raises(emit.EmitRefusedError) as e:
        _emit(run, (src.pk, 3, "permission denied on the ECS role"))
    assert f"finding {first.pk}" in str(e.value) and f"[{src.pk}]" in str(e.value)
    with pytest.raises(emit.EmitRefusedError):
        _emit(run, (src.pk, 3, "permission denied on the ECS role"), key="other", same_as=first.pk)
    assert _unchanged(first) and _label(first) == "single session"


def test_a_line_that_names_the_finding_is_about_it(w, first):
    src = _session(w, [f"Findings 12, {first.pk} and 90: permission denied on the ECS role"])
    with pytest.raises(emit.EmitRefusedError):
        _emit(_run(w), (src.pk, 0, "permission denied on the ECS role"))
    assert _unchanged(first)


def test_the_conversation_opened_about_it_is_about_it(w, first):
    src = _session(w, [SAID], metadata={findings.ASKED_ABOUT: str(first.pk)})
    with pytest.raises(emit.EmitRefusedError):
        _emit(_run(w), (src.pk, 0, "permission denied on the ECS role"))
    assert _unchanged(first)


def test_the_problem_hit_before_the_finding_was_opened_still_counts(w, first):
    src = _session(w, [LINES[1], _opened(first), SAID])
    out = _emit(_run(w), (src.pk, 0, "permission denied"))
    assert out.folded and out.pk == first.pk and out.seen == 2 and _label(out) == "pattern"


def test_a_session_that_opened_another_finding_still_counts(w, first):
    src = _session(w, [(f"{TOOL}get_output", {"output_id": first.pk + 1000}, "{}"),
                       (f"{TOOL}list_outputs", {}, json.dumps([{"id": int(f"{first.pk}7")}])), LINES[1]])
    assert _emit(_run(w), (src.pk, 4, "permission denied")).seen == 2


def test_a_real_sighting_counts_once_the_review_is_left_out(w, first):
    review = _session(w, [_opened(first), SAID])
    real = _session(w, LINES)
    run = _run(w)
    with pytest.raises(emit.EmitRefusedError) as e:
        _emit(run, (review.pk, 2, "permission denied on the ECS role"), (real.pk, 1, "permission denied"))
    assert f"[{review.pk}]" in str(e.value)
    assert _emit(run, (real.pk, 1, "permission denied")).seen == 2


def test_reviewing_a_done_finding_does_not_bring_it_back(w, first):
    findings.set_status(first, "done", by=w["owner"])
    src = _session(w, [_opened(first), SAID])
    with pytest.raises(emit.EmitRefusedError):
        _emit(_run(w), (src.pk, 2, "permission denied on the ECS role"))
    assert BrainOutput.objects.count() == 1


def test_opening_what_was_merged_into_it_is_opening_it(w, first):
    BrainOutput.objects.filter(pk=first.pk).update(body={**first.body, "merged_from": [{"id": 777, "key": "k"}]})
    src = _session(w, [(f"{TOOL}get_output", {"output_id": 777}, "{}"), SAID])
    with pytest.raises(emit.EmitRefusedError):
        _emit(_run(w), (src.pk, 2, "permission denied on the ECS role"))


@pytest.mark.parametrize("kind", needs.READING)
@pytest.mark.parametrize("looked", [_opened, _listed])
def test_a_session_that_opened_words_to_read_may_bring_them_up_to_date(w, first, kind, looked):
    BrainOutput.objects.filter(pk=first.pk).update(kind=kind)
    w["sys"].output_kinds = ["finding", kind]
    w["sys"].save()
    src = _session(w, ["go through the project", looked(first), f"Finding {first.pk} is out of date: the role is fixed"])
    out = emit.emit(_run(w), kind=kind, title="Deploys work again", key=KEY, source_ids=[src.pk], body={
        "summary": "The role is fixed.", "evidence": [{"source": src.pk, "index": 3, "quote": "the role is fixed"}]})
    assert out.folded and out.pk == first.pk
    assert (out.title, out.body["summary"]) == ("Deploys work again", "The role is fixed.")


def test_a_session_taken_out_of_words_to_read_stays_out(w, first):
    src = _session(w, [SAID])
    note = {"source": src.pk, "why": "not this project's", "through": 0}
    BrainOutput.objects.filter(pk=first.pk).update(kind="update_draft", body={**first.body, reviewing.UNCOUNTED: [note]})
    w["sys"].output_kinds = ["update_draft"]
    w["sys"].save()
    with pytest.raises(emit.EmitRefusedError):
        emit.emit(_run(w), kind="update_draft", title="t", key=KEY, source_ids=[src.pk], body={
            "evidence": [{"source": src.pk, "index": 0, "quote": "permission denied on the ECS role"}]})
