"""How well a learning run went at its own job: reading what it was served (`GET /api/brain/scorecard`'s run figures,
the runs list, and the `learning_run_health` alert).

A finding is about the sessions a run read and must quote one, so a run cannot write a finding about its own trouble:
answers lost on the way, a read refused, a tool or rail in its way. That is told two ways here, both counts and kinds,
never a session's words:

* **computed** from what canopy-web already knows: the reads served and the ones never acknowledged
  (`BrainRunRead.received`, `reading.acknowledge`), why each was not (`BrainRunRead.unconfirmed`), and the run's state;
* **reported** by the run's own turn (`report`, `brain_report`): what stopped it, in a line, with the sources it
  concerns, kept on the run (`BrainRun.problems`).

`verdict` folds them into one word per run: `running`, `failed` (its turn failed: `harness.alerts.turn_failure` tells
that), `blind` (served something and none of it arrived), `partial` (some of it did not), `troubled` (all arrived, but
it reported a problem) or `ok`."""
from __future__ import annotations

from django.db.models import Count, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from apps.common import redact
from apps.harness import auto_debug

from . import reading
from .models import BrainRun, BrainRunRead

OK, RUNNING, FAILED, BLIND, PARTIAL, TROUBLED = "ok", "running", "failed", "blind", "partial", "troubled"
VERDICTS = (OK, RUNNING, FAILED, BLIND, PARTIAL, TROUBLED)
#: The kinds of trouble a run may report.
KINDS = ("read", "tool", "budget", "other")
MAX_PROBLEMS, MAX_DETAIL = 10, 500
#: Why sessions a run was served stayed unconfirmed (`reading.acknowledge`), as people and the agent looking into it
#: read it.
WHY = {
    reading.WAITING: "the run made no further read call after it was sent them",
    reading.RESTARTED: "the run started reading again from the beginning instead of saying they arrived",
    reading.REPEATED: "the run sent an earlier position again (a retry after a lost answer, or two calls at once)",
    reading.SKIPPED: "the run confirmed a different page and never this one",
    reading.UNKNOWN: "the run sent back a position canopy never gave it",
    reading.REREAD: "someone asked for them to be read again",
    "": "the reason was not recorded (the run is from before canopy kept it)",
}
#: How many of a target's latest runs the scorecard lists.
RECENT = 10


class ReportRefusedError(Exception):
    pass


def reads_of(run_ids) -> dict[int, tuple[int, int, dict]]:
    """`{run id: (served, unreceived, {why: how many})}` for these runs."""
    out: dict[int, tuple[int, int, dict]] = {}
    for run_id, received, why, n in (BrainRunRead.objects.filter(run_id__in=list(run_ids)).order_by()
                                     .values_list("run_id", "received", "unconfirmed").annotate(n=Count("pk"))):
        served, lost, whys = out.get(run_id, (0, 0, {}))
        out[run_id] = (served + n, lost, whys) if received else (served + n, lost + n, {**whys, why: n})
    return out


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
    served, unreceived, why = (counts if counts is not None else reads_of([run.pk])).get(run.pk, (0, 0, {}))
    return {"run": run.pk, "health": verdict(run, served, unreceived), "served": served, "unreceived": unreceived,
            "unconfirmed": [{"reason": k, "count": n, "text": WHY.get(k, WHY[""])}
                            for k, n in sorted(why.items(), key=lambda x: (-x[1], x[0]))],
            "problems": [{"kind": p.get("kind", "other"), "detail": p.get("detail", ""),
                          "sources": p.get("sources", [])} for p in (run.problems or [])],
            "created_at": run.created_at, "finished_at": run.finished_at}


def what(row: dict) -> str:
    """What was wrong with an unhealthy run (`of_run`), as the end of a sentence that starts with it."""
    if row["health"] == BLIND:
        return f"read none of the {row['served']} sessions it was served{_because(row)}"
    if row["health"] == PARTIAL:
        return f"could not read {row['unreceived']} of the {row['served']} sessions it was served{_because(row)}"
    return "reported a problem with its own reading" if could_not_read(row) else "read its sessions and reported a problem"


def _because(row: dict) -> str:
    return " (" + "; ".join(f"{x['count']}: {x['text']}" for x in row["unconfirmed"]) + ")" if row["unconfirmed"] else ""


def could_not_read(row: dict) -> bool:
    """Did something stop this run (`of_run`) reading? That is what `alerts_run_health` raises. A run that read what it
    was served and also left notes (a tool in its way, where its budget ended) did its job."""
    if row["health"] in (BLIND, PARTIAL):
        return True
    return row["health"] == TROUBLED and (not row["served"] or any(p["kind"] == "read" for p in row["problems"]))


def needs_a_look(row: dict) -> bool:
    """Is there something for an agent to fix (`investigate`)? Ending at its budget is how a run ends, so that alone is
    not."""
    return could_not_read(row) or (row["health"] == TROUBLED and any(p["kind"] != "budget" for p in row["problems"]))


def said(row: dict) -> str:
    """The run's own reports in one line, what stopped its reading first and where its budget ended last."""
    order = sorted(row["problems"], key=lambda p: {"read": 0, "budget": 2}.get(p["kind"], 1))
    return "; ".join(f"{p['kind']}: {p['detail'].rstrip('.')}" for p in order)[:1500]


def investigate(run: BrainRun, turn) -> None:
    """A run that ended normally and hit trouble (`needs_a_look`) gets a debug turn, like a turn that failed
    (`auto_debug.on_turn_troubled`): the fault is in canopy's own reading, so an agent looks before any person is told.
    One investigation per class of trouble, whichever learner hit it. Counts, kinds and the run's scrubbed reports."""
    row = of_run(run)
    if not needs_a_look(row):
        return
    kinds = "reading" if row["unreceived"] else "+".join(sorted({p["kind"] for p in row["problems"]} - {"budget"})
                                                         or ["budget"])
    note = f"Learning run {run.pk} of {run.capability.slug} {what(row)}."
    if told := said(row):
        note += f" The run said: {told}."
    note += (" What it could not read does not count as learned, so the next run reads it again. The reading is "
             "apps/brain/reading.py in canopy-web, the procedure canopy's brain-learn skill.")
    if run.target_id:
        note += f" Once the fix is live, run_learning_target with target_id={run.target_id} shows whether it holds."
    auto_debug.on_turn_troubled(turn, kind=f"{auto_debug.LEARNING_RUN}{kinds}", note=note)


def of_targets(target_ids) -> dict[int, dict]:
    """Per target: its latest runs' health (newest first, `RECENT`) and how many of them were each verdict."""
    ranked = BrainRun.objects.filter(target_id__in=list(target_ids)).annotate(
        nth=Window(RowNumber(), partition_by="target_id", order_by="-pk"))
    latest: dict[int, list] = {}
    for r in (ranked.filter(nth__lte=RECENT).order_by("target_id", "-pk")
              .only("pk", "target_id", "state", "problems", "created_at", "finished_at")):
        latest.setdefault(r.target_id, []).append(r)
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
