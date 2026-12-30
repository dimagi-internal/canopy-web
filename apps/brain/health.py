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

import re
from datetime import timedelta

from django.db.models import Count, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from apps.common import github_public, redact
from apps.harness import auto_debug
from apps.harness.models import FailureInvestigation

from . import evidence, reading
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
    (`auto_debug.on_turn_troubles`): the fault is in canopy's own reading, so an agent looks before any person is told.
    One investigation per fault, whichever learner hit it, however it was filed (`_same_fault`), and one debug turn for
    all of a run's. Counts, kinds and the run's scrubbed reports.

    Sessions canopy knows never arrived are a fault of their own (`reading`), which what the run said of its reading
    explains. A fault the run says an open pull request fixes (`_fix_under_way`) sends nobody to look: it is counted on
    the investigation that pull request came from, else only kept on the run."""
    row = of_run(run)
    if not needs_a_look(row):
        return
    reported = [p for p in run.problems or [] if p.get("kind") != "budget"]
    if row["unreceived"] or not reported:
        about = [p for p in run.problems or [] if p.get("kind") in ("read", "budget")]
        groups = [("reading" if row["unreceived"] else "budget", about)]
        reported = [p for p in reported if p not in about]
    else:
        groups = []
    being_fixed = [p for p in reported if p.get("fix")]
    reported = [p for p in reported if not p.get("fix")]
    for p in reported:
        same = next((held for kind, held in groups if not kind and any(_same_fault(p, q) for q in held)), None)
        if same is None:
            groups.append(("", [p]))
        else:
            same.append(p)
    known = _under_investigation() if reported else []
    faults = [(f"{auto_debug.LEARNING_RUN}{kind}" if kind else _filed_as(held, known),
               _note(run, row if kind else {**row, "health": TROUBLED}, held)) for kind, held in groups]
    for (_, held), inv in zip(groups, auto_debug.on_turn_troubles(turn, faults) if faults else [], strict=True):
        if inv is not None:
            for p in held:
                p["investigation"] = inv.pk
    counted = set()
    for p in being_fixed:
        if (inv_id := _came_from(p["fix"], turn)) is not None:
            p["investigation"] = inv_id
            if inv_id not in counted:
                auto_debug.count_on(inv_id, turn)
                counted.add(inv_id)
    BrainRun.objects.filter(pk=run.pk).update(problems=run.problems)


#: How far back a fault still being looked into is recognised.
SAME_FAULT_WITHIN = timedelta(days=30)
_WORD = re.compile(r"[a-z]{4,}")
#: A session named in the text rather than in `sources`.
_SOURCE = re.compile(r"\bsources? (\d+)", re.IGNORECASE)


def _same_fault(a: dict, b: dict) -> bool:
    """Do two reported problems describe one fault? Runs word one fault differently and file it under different kinds,
    so by what they say: about a session both name, a few words in common are enough; otherwise, half of them."""
    x, y = (set(_WORD.findall(p.get("detail", "").lower())) for p in (a, b))
    shared = len(x & y) / (min(len(x), len(y)) or 1)
    return shared >= (0.2 if _sources(a) & _sources(b) else 0.5)


def _sources(p: dict) -> set[int]:
    return {*(p.get("sources") or []), *(int(n) for n in _SOURCE.findall(p.get("detail", "")))}


def _under_investigation() -> list[tuple[dict, str]]:
    """The problems recent runs reported whose investigation is not over, newest first, each with what that is filed as.
    Not one an open pull request fixes: it is only counted there (`_came_from`), and may be another fault's."""
    problems = [p for got in BrainRun.objects.filter(created_at__gte=timezone.now() - SAME_FAULT_WITHIN)
                .exclude(problems=[]).order_by("-pk").values_list("problems", flat=True)
                for p in got if p.get("investigation") and not p.get("fix")]
    filed = dict(FailureInvestigation.objects.filter(pk__in={p["investigation"] for p in problems})
                 .exclude(status=FailureInvestigation.RESOLVED).values_list("pk", "normalized_note"))
    return [(p, filed[p["investigation"]]) for p in problems
            if p["investigation"] in filed and p.get("kind") != "budget"]


def _fix_under_way(url: str) -> dict:
    """What canopy keeps of the pull request a run says fixes its problem, while GitHub shows anyone that it is open:
    `{url, investigations}`, those its text names. {} when it is not, or cannot be read: then an agent looks."""
    of = evidence.pull_request(url)
    if of is None:
        raise ReportRefusedError("`fixed_by` is the address of a GitHub pull request")
    try:
        page = github_public.pull_request(*of)
    except github_public.Unread:
        return {}
    if page.get("state") != "open":
        return {}
    return {"url": f"https://github.com/{of[0]}/pull/{of[1]}".lower(),
            "investigations": sorted({int(n) for n in _INVESTIGATION.findall(str(page.get("body") or ""))})[:20]}


#: How a debug turn's pull request names what it was sent for.
_INVESTIGATION = re.compile(r"\binvestigation #?(\d{1,9})\b", re.IGNORECASE)


def _came_from(fix: dict, turn) -> int | None:
    """The investigation `fix` came from: the one an earlier report of the same pull request is on, else the one its
    text names; of `turn`'s organisation, about learning runs, and not over. None when there is none, or more than one:
    a report never counts on a fault it may not be."""
    debugger = auto_debug.debugger_for(turn.tenant_slug)
    if debugger is None:
        return None
    before = {p["investigation"] for got in BrainRun.objects.filter(created_at__gte=timezone.now() - SAME_FAULT_WITHIN)
              .exclude(problems=[]).values_list("problems", flat=True)
              for p in got if p.get("investigation") and (p.get("fix") or {}).get("url") == fix["url"]}
    for ids in (before, fix["investigations"]):
        live = list(FailureInvestigation.objects.filter(pk__in=ids, workspace_id=debugger.workspace_id,
                                                        normalized_note__startswith=auto_debug.LEARNING_RUN)
                    .exclude(status=FailureInvestigation.RESOLVED)
                    .exclude(normalized_note=f"{auto_debug.LEARNING_RUN}reading")     # any fault can lose sessions
                    .values_list("pk", flat=True))
        if live:
            return live[0] if len(live) == 1 else None
    return None


def _filed_as(held: list[dict], known: list[tuple[dict, str]]) -> str:
    """The `kind` to record a fault under: what the investigation of the same fault has, else its own words."""
    for p, filed in known:
        if any(_same_fault(p, q) for q in held):
            return filed
    return f"{auto_debug.LEARNING_RUN}{held[0]['kind']}: {auto_debug.normalize_note(held[0]['detail'])}"


def _note(run: BrainRun, row: dict, held: list[dict]) -> str:
    """What the debugger is told of one fault of `run`: `held` is what the run said about it."""
    about = {**row, "problems": held}
    note = f"Learning run {run.pk} of {run.capability.slug} {what(about)}."
    if told := said(about):
        note += f" The run said: {told}."
    if row["unreceived"] or not row["served"]:                 # else every session arrived
        note += " What it could not read does not count as learned, so the next run reads it again."
    note += " The reading is apps/brain/reading.py in canopy-web, the procedure canopy's brain-learn skill."
    if run.target_id:
        note += f" Once the fix is live, run_learning_target with target_id={run.target_id} shows whether it holds."
    return note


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


def report(run: BrainRun, *, kind: str, detail: str, sources=(), fixed_by: str = "") -> dict:
    """The run's own turn says what stopped it. Kept on the run, scrubbed, at most `MAX_PROBLEMS`; with the open pull
    request that already fixes it, if it gave one (`_fix_under_way`)."""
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
    if fixed_by.strip() and (fix := _fix_under_way(fixed_by.strip())):
        item["fix"] = fix
    BrainRun.objects.filter(pk=run.pk).update(problems=[*have, item])
    run.problems = [*have, item]
    return item
