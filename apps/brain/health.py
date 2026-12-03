"""How well a learning run went at its own job: reading what it was served (`GET /api/brain/scorecard`'s run figures,
the runs list, and the `learning_run_health` alert).

A finding is about the sessions a run read and must quote one, so a run cannot write a finding about its own trouble:
answers lost on the way, a read refused, a tool or rail in its way. That is told two ways here, both counts and kinds,
never a session's words:

* **computed** from what canopy-web already knows: the reads served and the ones never acknowledged
  (`BrainRunRead.received`, `reading.acknowledge`), and the run's state;
* **reported** by the run's own turn (`report`, `brain_report`): what stopped it, in a line, with the sources it
  concerns, kept on the run (`BrainRun.problems`).

`verdict` folds them into one word per run: `running`, `failed` (its turn failed: `harness.alerts.turn_failure` tells
that), `blind` (served something and none of it arrived), `partial` (some of it did not), `troubled` (all arrived, but
it reported a problem) or `ok`."""
from __future__ import annotations

from django.db.models import Count, Q
from django.utils import timezone

from apps.common import redact

from .models import BrainRun, BrainRunRead

OK, RUNNING, FAILED, BLIND, PARTIAL, TROUBLED = "ok", "running", "failed", "blind", "partial", "troubled"
VERDICTS = (OK, RUNNING, FAILED, BLIND, PARTIAL, TROUBLED)
#: What is wrong enough to tell its accountable person (`alerts_run_health`); a failed turn has its own alert.
UNHEALTHY = (BLIND, PARTIAL, TROUBLED)
#: The kinds of trouble a run may report.
KINDS = ("read", "tool", "budget", "other")
MAX_PROBLEMS, MAX_DETAIL = 10, 500
#: How many of a target's latest runs the scorecard lists.
RECENT = 10


class ReportRefusedError(Exception):
    pass


def reads_of(run_ids) -> dict[int, tuple[int, int]]:
    """`{run id: (served, unreceived)}` for these runs."""
    rows = (BrainRunRead.objects.filter(run_id__in=list(run_ids)).values("run_id")
            .annotate(n=Count("pk"), lost=Count("pk", filter=Q(received=False))))
    return {r["run_id"]: (r["n"], r["lost"]) for r in rows}


def verdict(run: BrainRun, served: int, unreceived: int) -> str:
    if run.state == BrainRun.OPEN:
        return RUNNING
    if run.state == BrainRun.FAILED:
        return FAILED
    if served and unreceived >= served:
        return BLIND
    if unreceived:
        return PARTIAL
    return TROUBLED if run.problems else OK


def of_run(run: BrainRun, counts: dict | None = None) -> dict:
    served, unreceived = (counts if counts is not None else reads_of([run.pk])).get(run.pk, (0, 0))
    return {"run": run.pk, "health": verdict(run, served, unreceived), "served": served, "unreceived": unreceived,
            "problems": [{"kind": p.get("kind", "other"), "detail": p.get("detail", ""),
                          "sources": p.get("sources", [])} for p in (run.problems or [])],
            "created_at": run.created_at, "finished_at": run.finished_at}


def of_targets(target_ids) -> dict[int, dict]:
    """Per target: its latest runs' health (newest first, `RECENT`) and how many of them were each verdict."""
    runs = list(BrainRun.objects.filter(target_id__in=list(target_ids)).order_by("target_id", "-pk")
                .only("pk", "target_id", "state", "problems", "created_at", "finished_at"))
    latest: dict[int, list] = {}
    for r in runs:
        got = latest.setdefault(r.target_id, [])
        if len(got) < RECENT:
            got.append(r)
    counts = reads_of(r.pk for got in latest.values() for r in got)
    out = {}
    for tid, got in latest.items():
        rows = [of_run(r, counts) for r in got]
        out[tid] = {"runs": rows, "health": {v: sum(1 for x in rows if x["health"] == v) for v in VERDICTS}}
    return out


def report(run: BrainRun, *, kind: str, detail: str, sources=()) -> dict:
    """The run's own turn says what stopped it. Kept on the run, scrubbed, at most `MAX_PROBLEMS`."""
    if run.state != BrainRun.OPEN:
        raise ReportRefusedError("this run is over")
    if kind not in KINDS:
        raise ReportRefusedError(f"kind is one of {', '.join(KINDS)}")
    text = redact.redact_text((detail or "").strip())[0][:MAX_DETAIL]
    if not text:
        raise ReportRefusedError("say what stopped the run, in a line")
    have = list(run.problems or [])
    if len(have) >= MAX_PROBLEMS:
        raise ReportRefusedError(f"a run keeps at most {MAX_PROBLEMS} problems: end it and say the rest in its reply")
    item = {"kind": kind, "detail": text, "sources": sorted({int(s) for s in sources or []})[:50],
            "at": timezone.now().isoformat()}
    BrainRun.objects.filter(pk=run.pk).update(problems=[*have, item])
    run.problems = [*have, item]
    return item
