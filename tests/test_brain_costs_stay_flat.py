"""Brain's bookkeeping costs the same however much a run read: people, lineage and health are read for a page, not
per row, and what each records is unchanged by that."""
from __future__ import annotations

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.brain import emit, lineage, sources
from apps.brain.models import BrainOutput, BrainRun, BrainRunArtifact, BrainRunRead, OutputLineage
from apps.canopy_sessions.models import Session, SessionParticipant
from tests.fixtures.brain_world import brain_world
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

w = built_once(brain_world)


def _run(w, n: int) -> tuple[BrainRun, list]:
    """A run of the system learner that read `n` sessions of alice's, bob in each."""
    run = BrainRun.objects.create(capability=w["sys"], subject_type="system", subject=f"acme-{n}", scope="acme")
    read = []
    for _ in range(n):
        s = Session.objects.create(workspace=w["ws"], created_by=w["alice"], origin=Session.ORIGIN_WEB)
        SessionParticipant.objects.create(session=s, user=w["bob"])
        read.append(sources.for_session(s))
        BrainRunRead.objects.create(run=run, source=read[-1])
    return run, read


def _out(w) -> BrainOutput:
    return BrainOutput.objects.create(capability=w["sys"], kind="finding", workspace=w["ws"], subject_type="system",
                                      subject="acme")


def _queries(work) -> int:
    with CaptureQueriesContext(connection) as ctx:
        work()
    return len(ctx)


def test_an_outputs_lineage_is_written_in_the_same_queries_however_much_was_read(w):
    few, many = _run(w, 1), _run(w, 9)
    a, b = _out(w), _out(w)
    assert _queries(lambda: emit.write_lineage(few[0], a, cited=[few[1][0].pk])) == _queries(
        lambda: emit.write_lineage(many[0], b, cited=[many[1][0].pk]))
    rows = OutputLineage.objects.filter(output_kind="brain.output", output_id=str(b.pk))
    assert rows.count() == 9 and [r.source_id for r in rows.filter(cited=True)] == [many[1][0].pk]
    assert all(r.participant_scope == sorted([w["alice"].pk, w["bob"].pk]) for r in rows)


def test_writing_it_again_adds_a_cite_and_changes_nobody(w):
    run, read = _run(w, 2)
    out = _out(w)
    emit.write_lineage(run, out, cited=[])
    OutputLineage.objects.filter(output_id=str(out.pk), source=read[0]).update(participant_scope=[7])
    emit.write_lineage(run, out, cited=[read[0].pk])
    emit.write_lineage(run, out, cited=[])                               # a cite once made stays
    rows = {r.source_id: r for r in OutputLineage.objects.filter(output_id=str(out.pk))}
    assert len(rows) == 2 and rows[read[0].pk].cited and not rows[read[1].pk].cited
    assert rows[read[0].pk].participant_scope == [7]                     # who was in it when it was first written


def test_an_artifacts_lineage_names_everyone_in_what_was_read(w):
    run, _ = _run(w, 3)
    art = lineage.record(run, "link", "https://example.org/x")
    lineage.record(run, "link", "https://example.org/x")
    rows = OutputLineage.objects.filter(output_kind=lineage.ARTIFACT_KIND, output_id=str(art.pk))
    assert rows.count() == 3 and BrainRunArtifact.objects.count() == 1
    assert all(r.participant_scope == sorted([w["alice"].pk, w["bob"].pk]) for r in rows)
