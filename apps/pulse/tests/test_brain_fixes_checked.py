"""Label-free checks on Brain's fixes: a regression test as proof, an outcome signal whose numbers either moved or did not,
and a fix the people reopened. All of it from metadata alone, held to the arithmetic here."""
from __future__ import annotations

import datetime as dt

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.agents.models import Agent
from apps.brain import emit, evidence, facts, findings, judgment, outcomes
from apps.brain.models import BrainOutput
from apps.events import activity
from apps.events.models import Activity, Event
from apps.pulse import measures, weeks
from apps.pulse.counts import count
from tests.fixtures.brain_findings import finding_world, start_run
from tests.fixtures.brain_world import brain_world, user

pytestmark = pytest.mark.django_db
NOW = dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.UTC)


def _finding(w, body=None, status="open"):
    return BrainOutput.objects.create(capability=w["sys"], kind=findings.FINDING, workspace=w["ws"],
                                      subject_type="system", subject="acme", title="t",
                                      body={"type": "defect", **(body or {})}, status=status)


def _agent(w, slug="hal"):
    return Agent.objects.create(slug=slug, name=slug.title(), owner=w["owner"], workspace=w["ws"], user=user(f"{slug}-l"))


def _turns(slug, at, *, done, failed):
    for i in range(done + failed):
        activity.emit(activity.TURN_FINISHED, workspace="acme", at=at, ref=f"{slug}{at:%j}{i}",
                      meta={"status": "done" if i < done else "failed"},
                      agent=Agent.objects.get(slug=slug))


def _calls(tool, at, *, ok, errors):
    for i in range(ok + errors):
        activity.emit(activity.MCP_CALL, workspace="acme", at=at, ref=f"m{tool}{at:%j}{i}",
                      meta={"tool": tool, "ok": i < ok})


# ---- a regression test as a reference --------------------------------------------------------------------------

def test_a_test_reference_names_a_repo_a_path_and_maybe_the_test():
    owner = user("o")
    got = evidence.normalize(["test:dimagi-internal/canopy-web:apps/brain/tests/test_x.py::test_y[a-b]",
                              "test:a/b:src/x.test.ts"], user=owner)
    assert got == [{"kind": "test", "url": "https://github.com/dimagi-internal/canopy-web/blob/HEAD/"
                                           "apps/brain/tests/test_x.py#test_y%5Ba-b%5D"},
                   {"kind": "test", "url": "https://github.com/a/b/blob/HEAD/src/x.test.ts"}]
    assert evidence.proven(got + [{"kind": "pr", "url": "https://github.com/a/b/pull/1"}]) == 2
    for bad in ("test:canopy-web:x.py", "test:a/b:../etc/passwd", "test:a/b:", "test:a/b:x.py::", "test:a/b:x y.py::t",
                "test:a/b:x.ts::a\nb", "test:a/b:x.ts:: a"):
        with pytest.raises(evidence.RefRefusedError):
            evidence.normalize([bad], user=owner)


def test_a_test_named_by_a_sentence_is_a_reference():
    """Frontend tests are named so: the list > what it says."""
    got = evidence.normalize(["test:a/b:src/x.test.ts::the list > says why"], user=user("o"))
    assert got == [{"kind": "test", "url": "https://github.com/a/b/blob/HEAD/src/x.test.ts#the%20list%20%3E%20says%20why"}]


def test_a_fix_done_with_a_test_says_so_on_its_fact_and_the_graph_takes_no_test_as_the_change():
    from apps.brain.knowledge import project as kp

    w = brain_world()
    out = _finding(w)
    refs = evidence.normalize(["test:a/b:t/test_x.py::test_y", "https://github.com/a/b/pull/9"], user=w["owner"])
    out = findings.set_status(out, findings.DONE, by=w["owner"], refs=refs)
    done = Activity.objects.get(kind=activity.BRAIN_FINDING_DONE).meta
    assert done["refs"] == 2 and done["tests"] == 1 and "signal" not in done
    fixed_by = [d.object.key for d in kp.output_facts(out) if d.predicate == "fixed_by"]
    assert fixed_by == ["https://github.com/a/b/pull/9"]


# ---- the outcome signal ----------------------------------------------------------------------------------------

def test_a_signal_is_one_of_a_closed_list_and_names_an_agent_that_exists():
    w = brain_world()
    _agent(w)
    assert outcomes.check_signal("agent_failed_runs:Hal") == "agent_failed_runs:hal"
    assert outcomes.check_signal("mcp_tool_errors:brain_*") == "mcp_tool_errors:brain_*"
    for bad in ("agent_failed_runs:nobody", "agent_failed_runs:h*", "tokens:hal", "mcp_tool_errors:", "failure"):
        with pytest.raises(ValueError):
            outcomes.check_signal(bad)


def test_the_verdict_is_a_two_proportion_test_with_a_floor_on_how_many():
    assert outcomes.verdict(10, 19, 0, 40) == outcomes.TOO_FEW                   # under 20 before
    assert outcomes.verdict(10, 40, 1, 40) == outcomes.IMPROVED                  # 25% -> 2.5%
    assert outcomes.verdict(4, 40, 3, 40) == outcomes.NO_CHANGE                  # 10% -> 7.5% is noise
    assert outcomes.verdict(1, 40, 10, 40) == outcomes.WORSE
    assert outcomes.verdict(0, 40, 0, 40) == outcomes.NO_CHANGE                  # nothing failed either side


def test_a_done_finding_shows_whether_its_numbers_moved(monkeypatch):
    w = brain_world()
    _agent(w)
    fixed = NOW - dt.timedelta(days=20)
    _turns("hal", fixed - dt.timedelta(days=3), done=15, failed=10)               # 40% failed before
    _turns("hal", fixed + dt.timedelta(days=3), done=29, failed=1)                # ~3% after
    _turns("hal", fixed, done=0, failed=30)                                       # the fix day is in neither
    _calls("brain_read", fixed - dt.timedelta(days=2), ok=20, errors=5)
    _calls("brain_emit", fixed + dt.timedelta(days=2), ok=24, errors=1)
    _calls("other", fixed + dt.timedelta(days=2), ok=0, errors=50)
    stated = _finding(w, {"outcome_signal": "mcp_tool_errors:brain_*"}, status="done")
    derived = _finding(w, {"fix_belongs": {"agent": "Hal"}}, status="done")
    unnamed = _finding(w, {"fix_belongs": {"agent": "ghost"}}, status="done")
    fresh = _finding(w, {"fix_belongs": {"agent": "hal"}}, status="done")
    BrainOutput.objects.filter(pk__in=[stated.pk, derived.pk, unnamed.pk]).update(status_at=fixed)
    BrainOutput.objects.filter(pk=fresh.pk).update(status_at=NOW - dt.timedelta(days=3))
    rows = list(BrainOutput.objects.filter(pk__in=[stated.pk, derived.pk, unnamed.pk, fresh.pk]))
    got = outcomes.checks(rows, now=NOW)
    assert set(got) == {stated.pk, derived.pk, fresh.pk}                        # no agent "ghost": no signal
    assert got[derived.pk]["derived"] and got[derived.pk]["signal"] == "agent_failed_runs:hal"
    assert (got[derived.pk]["before"]["total"], got[derived.pk]["before"]["bad"]) == (25, 10)
    assert got[derived.pk]["after"]["total"] == 30 and got[derived.pk]["verdict"] == outcomes.IMPROVED
    assert got[stated.pk]["before"]["total"] == 25 and got[stated.pk]["after"]["total"] == 25
    assert got[stated.pk]["verdict"] == outcomes.NO_CHANGE and not got[stated.pk]["derived"]
    assert got[fresh.pk]["verdict"] == outcomes.WAITING


def test_an_emit_or_a_restatement_with_a_signal_off_the_list_is_refused():
    w = finding_world()
    run, [src] = start_run(w)
    body = {"type": "defect", "evidence": [{"source": src, "index": 1, "quote": "permission denied"}]}
    with pytest.raises(emit.EmitRefusedError, match="outcome_signal"):
        emit.emit(run, kind="finding", title="x", source_ids=[src], body={**body, "outcome_signal": "vibes:up"})
    out = emit.emit(run, kind="finding", title="x", source_ids=[src],
                    body={**body, "outcome_signal": "agent_failed_runs:ADA"})
    assert out.body["outcome_signal"] == "agent_failed_runs:ada"
    with pytest.raises(judgment.JudgmentError):
        judgment.restate(out, {}, body={"outcome_signal": "agent_failed_runs:nobody"})


def test_a_fixer_names_the_signal_when_marking_done_and_the_fact_carries_it():
    w = brain_world()
    _agent(w)
    out = findings.set_status(_finding(w), findings.DONE, by=w["owner"], signal="agent_failed_runs:hal")
    assert out.body["outcome_signal"] == "agent_failed_runs:hal" and out.body["type"] == "defect"
    assert Activity.objects.get(kind=activity.BRAIN_FINDING_DONE).meta["signal"] == "agent_failed_runs:hal"
    with pytest.raises(ValueError):
        findings.set_status(_finding(w), findings.ACCEPTED, by=w["owner"], signal="agent_failed_runs:hal")
    derived = findings.set_status(_finding(w, {"fix_belongs": {"agent": "hal"}}), findings.DONE, by=w["owner"])
    meta = Activity.objects.filter(kind=activity.BRAIN_FINDING_DONE, meta__output=derived.pk).get().meta
    assert meta["signal"] == "agent_failed_runs:hal" and meta["signal_derived"] is True
    later = findings.add_refs(derived, [], by=w["owner"], signal="mcp_tool_errors:brain_read")
    assert later.body["outcome_signal"] == "mcp_tool_errors:brain_read"
    assert Activity.objects.get(kind=activity.BRAIN_FINDING_EVIDENCED).meta["signal"] == "mcp_tool_errors:brain_read"


# ---- reopened --------------------------------------------------------------------------------------------------

def test_a_done_finding_set_back_is_reopened_once_per_change():
    w = brain_world()
    out = findings.set_status(_finding(w), findings.DONE, by=w["owner"])
    findings.set_status(out, findings.ACCEPTED, by=w["owner"])
    findings.set_status(out, findings.OPEN, by=w["owner"])                      # accepted -> open is no reopening
    got = list(Activity.objects.filter(kind=activity.BRAIN_FINDING_REOPENED).values_list("meta", flat=True))
    assert len(got) == 1 and got[0]["from"] == "done" and got[0]["to"] == "accepted"


# ---- the Learning lens -----------------------------------------------------------------------------------------

def _fact(kind, at, ref="", meta=None):
    return activity.emit(kind, workspace="acme", at=at, ref=ref, meta=meta or {})


def test_the_learning_lens_counts_fixes_proven_by_a_test_reopened_and_whose_numbers_improved():
    w = brain_world()
    _agent(w)
    shown = weeks.recent(2, now=NOW)
    this = shown[-1].start + dt.timedelta(days=1)
    _fact(activity.BRAIN_FINDING_DONE, this, "brain-output:1:done:a", {"output": 1, "refs": 2, "tests": 1})
    _fact(activity.BRAIN_FINDING_DONE, this, "brain-output:2:done:a", {"output": 2, "refs": 1})
    _fact(activity.BRAIN_FINDING_EVIDENCED, NOW, "brain-output:2:refs:a", {"output": 2, "refs": 2, "tests": 1})
    _fact(activity.BRAIN_FINDING_DONE, this, "brain-output:3:done:a", {"output": 3, "refs": 1})
    _fact(activity.BRAIN_FINDING_DONE, this, "brain-output:4:done:a", {"output": 4})
    _fact(activity.BRAIN_FINDING_REOPENED, this, "brain-output:4:reopened:a", {"output": 4})
    # the last week's outcome cohort: done 14-21 days before it began
    fixed = shown[-1].start - dt.timedelta(days=17)
    _fact(activity.BRAIN_FINDING_DONE, fixed, "brain-output:5:done:a", {"output": 5, "signal": "agent_failed_runs:hal"})
    _fact(activity.BRAIN_FINDING_DONE, fixed, "brain-output:6:done:a", {"output": 6})
    _fact(activity.BRAIN_FINDING_EVIDENCED, NOW, "brain-output:6:refs:a",
          {"output": 6, "signal": "mcp_tool_errors:brain_read"})
    _fact(activity.BRAIN_FINDING_DONE, fixed, "brain-output:7:done:a", {"output": 7, "signal": "mcp_tool_errors:x"})
    _fact(activity.BRAIN_FINDING_DONE, fixed, "brain-output:8:done:a",            # a guess, not counted
          {"output": 8, "signal": "agent_failed_runs:hal", "signal_derived": True})
    _turns("hal", fixed - dt.timedelta(days=2), done=12, failed=8)
    _turns("hal", fixed + dt.timedelta(days=2), done=20, failed=0)
    _calls("brain_read", fixed - dt.timedelta(days=2), ok=18, errors=2)
    _calls("brain_read", fixed + dt.timedelta(days=2), ok=18, errors=2)
    c = count(["acme"], shown)
    first, last = c[shown[0].key], c[shown[-1].key]
    m = measures.BY_KEY
    assert m["fixed_with_test_pct"].value(last, first) == 50.0                  # #1, and #2 by a later test
    assert m["fixes_reopened"].value(last, first) == 1
    assert (last.fix_signal_cohort, last.fix_signal_judged) == (3, 2)           # #7 has too few calls
    assert m["fix_improved_pct"].value(last, first) == 50.0                     # hal improved; brain_read did not move
    assert m["fix_improved_pct"].value(first, None) is None


# ---- the backfill ----------------------------------------------------------------------------------------------

def test_the_backfill_puts_a_derived_signal_on_past_fixes_and_writes_past_reopenings_once():
    w = brain_world()
    _agent(w)
    named = findings.set_status(_finding(w, {"fix_belongs": {"agent": "hal"}}), findings.DONE, by=w["owner"])
    nobody = findings.set_status(_finding(w, {"fix_belongs": {"agent": "ghost"}}), findings.DONE, by=w["owner"])
    for f in Activity.objects.filter(kind=activity.BRAIN_FINDING_DONE):
        Activity.objects.filter(pk=f.pk).update(meta={k: v for k, v in f.meta.items()
                                                      if k not in ("signal", "signal_derived")})
    Event.objects.create(source="brain.output", kind="output.status", workspace=w["ws"], summary="s",
                         payload={"output": named.pk, "from": "done", "to": "open", "by_id": w["owner"].pk},
                         first_seen_at=timezone.now())
    call_command("backfill_activity", only="signals,reopened")
    call_command("backfill_activity", only="signals,reopened")
    metas = {f.meta["output"]: f.meta for f in Activity.objects.filter(kind=activity.BRAIN_FINDING_DONE)}
    assert metas[named.pk]["signal"] == "agent_failed_runs:hal" and metas[named.pk]["signal_derived"] is True
    assert "signal" not in metas[nobody.pk]
    reopened = Activity.objects.filter(kind=activity.BRAIN_FINDING_REOPENED)
    assert reopened.count() == 1 and reopened.get().meta["to"] == "open"


def test_the_signals_migration_does_nothing_on_a_database_with_no_done_facts(monkeypatch):
    import importlib

    from django.apps import apps as live

    seeding = importlib.import_module("apps.pulse.migrations.0004_seed_fix_signals_and_reopened")
    called = []
    monkeypatch.setattr(seeding, "call_command", lambda *a, **kw: called.append(kw))
    seeding.seed(live, None)
    assert called == []
    brain_world()
    _fact(activity.BRAIN_FINDING_DONE, NOW, "brain-output:1:done:a", {"output": 1})
    seeding.seed(live, None)
    assert called == [{"only": "signals,reopened", "days": 365}]
    assert facts.fix_meta  # the backfill's rule is the live one
