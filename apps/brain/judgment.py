"""How sure a learner is of a finding, what is at stake, what should happen to it, and a claim that can be checked later.

Every `finding` a run emits carries one (`BrainOutput.judgment`, `schemas.BrainJudgmentIn`): `confidence` (0 to 1) and
the `basis` it rests on; `stakes` (low, or high: security, who may see or do what, money, sends outside, hard to undo);
`route`, the next step (`act`: an agent ships the fix itself; `digest`: tell people in the next summary; `hold`: wait to
see it again; `owner`: only a person can decide, asked as one `question`); a `prediction`, a claim that will be plainly
true or false by `check_by`; and the `link` of the PR or task acting on it. High stakes never route to `act`.

A prediction is marked `held` or not by a later run of the same learner and subject (`brain_mark_prediction`), which is
told the ones due (`due_for`, in its context). A marked one moves to `scored` with the confidence it was made at, so the
scorecard says how often each band of confidence is right (`bands`). A mark also says `because`: what a miss was (`MISSED`:
the fix was too weak, the cause was wrong, there never was a fix, ...) or what a success rests on (`HELD`: seen going right,
or only not met). It explains the record and never changes it: the learner's own word may not excuse a fix that failed.
What may is when it was seen: a miss seen only in sessions that began before the fix was in (`_from_before`, the server's own
dates) says nothing of the fix, so it is not counted and the claim is asked again `AGAIN_DAYS` later. A pending prediction outlives a repeat (`folded`):
a finding seen weekly would otherwise never be checked. `restate` is the people's (and an admin agent's) correction of
an open finding's words and judgment, its evidence left alone, and its waiting prediction too unless a new one is given.

A question is about the words it was asked with. A repeat that changes them and brings no judgment (only a `finding` must
bring one) writes down which words those were (`repeated`), and the question is out of date for as long as the finding says
something else (`out_of_date`): it is put to nobody until a judgment comes with the words again."""
from __future__ import annotations

import datetime as dt
import hashlib
import json

from django.db import transaction
from django.utils import timezone

from apps.workspaces import services as wsvc

from . import facts, outcomes
from .knowledge import project as knowledge
from .knowledge.consolidate import GRACE
from .models import AGGREGATE, BrainOutput, BrainRun, BrainRunRead, OutputLineage

ACT, DIGEST, HOLD, OWNER = "act", "digest", "hold", "owner"
ROUTES = (ACT, DIGEST, HOLD, OWNER)
#: How far ahead a prediction may be checked: long enough to see, soon enough to learn from.
MAX_CHECK_DAYS = 90
#: How many due predictions a run is told at most, oldest first.
MAX_DUE_IN_CONTEXT = 20
#: How many marked predictions an output keeps.
SCORED_KEPT = 20
#: Why a prediction did not come true. The first is what to do again, the second what to think again; from `bad_claim` on,
#: the check says little about the fix.
MISSED = ("weak_fix", "less_often", "wrong_cause", "no_fix", "not_a_problem", "bad_claim", "other_problem", "before_fix")
#: How long a claim waits again when all that spoke against it was from before the fix.
AGAIN_DAYS = 14
#: What a prediction that came true rests on: the situation came up and went right, the code was read, or it never came up.
HELD = ("seen_working", "code_only", "not_met")
#: The confidence bands of the scorecard, as (from, below).
BANDS = ((0.0, 0.5), (0.5, 0.7), (0.7, 0.9), (0.9, 1.01))
#: How fast what a learner was sure of stops being believed: half of it every this many days since the problem last
#: happened or somebody last checked it. Short on purpose: a problem that is still there comes back within days (95% of
#: repeats within five), so at the usual 75% a finding stays ready to start for six days, and a repeat makes it new again.
HALF_LIFE_DAYS = 10
#: Body fields a restatement may not touch: what was read, and what was merged in.
KEPT_IN_BODY = ("evidence", "examples", "merged_from", "uncounted")
#: Body fields that are not what a finding says: what was read, labels, how it was checked, the fixer's note.
NOT_WORDS = (*KEPT_IN_BODY, "facts", "severity", "type", "signal", "fix_belongs", "proof", "not_checked", "worth_knowing",
             outcomes.FIELD)
#: In a judgment, the words its question was asked of (`words`), once a repeat brought none: without it they are the ones
#: the finding has. And what a question taken from a merged twin stands in for (`take_question`).
ASKED_OF, INSTEAD_OF = "asked_of", "instead_of"
#: In a restated judgment, the runs that had seen it and what the judgment it replaced said (`restated_over`).
REPLACED = "replaced"


class JudgmentError(ValueError):
    """A judgment, restatement or mark that may not be written, with why."""


def stated(data: dict, *, now=None) -> dict:
    """The judgment to keep for `data` (a dumped `BrainJudgmentIn`): scrubbed, its prediction's day checked and the
    confidence it was made at written with it."""
    from .emit import _scrub  # noqa: PLC0415 — cycle: emit -> findings -> judgment

    today = (now or timezone.now()).date()
    data = _scrub(data)
    p = data["prediction"]
    if p is None:                                    # a restatement that makes no new claim (`restate`)
        return {**data, "scored": []}
    check_by = dt.date.fromisoformat(str(p["check_by"]))
    if not today < check_by <= today + dt.timedelta(days=MAX_CHECK_DAYS):
        raise JudgmentError(f"prediction.check_by must be a day after today ({today}) and within {MAX_CHECK_DAYS} days")
    prediction = {"claim": p["claim"], "check_by": check_by.isoformat(), "confidence": data["confidence"]}
    return {**data, "prediction": prediction, "scored": []}


def sure_now(out: BrainOutput, happened_at: dt.datetime | None, now: dt.datetime) -> float | None:
    """How sure to be of `out` today: its stated confidence, halved every `HALF_LIFE_DAYS` since the later of when it
    last happened (`happened_at`, its `happened.times`) and when somebody last checked it (`checked_at`). None when
    nobody rated it. The stated confidence itself never changes: calibration (`bands`, the audits) is scored on it.
    An aggregate pattern never shows when it happened (`api_admin._UNTRACEABLE`), so it ages from when it was read."""
    c = (out.judgment or {}).get("confidence")
    if not isinstance(c, (int, float)):
        return None
    at = (happened_at if out.capability.purpose_class != AGGREGATE else None) or out.last_seen_at or out.created_at
    days = max((now - max(at, out.checked_at or at)).days, 0)      # whole days: a fresh one is as sure as it was stated
    return c * 0.5 ** (days / HALF_LIFE_DAYS)


def asked(j: dict | None) -> str:
    """The question a judgment puts to a person, out of date or not; "" when it puts none."""
    j = j or {}
    return str(j.get("question") or "").strip() if j.get("route") == OWNER else ""


def _plain(v) -> str:
    """The words in `v`, whatever holds them, without their case and spacing."""
    if isinstance(v, dict):
        v = " ".join(f"{k} {_plain(v[k])}" for k in sorted(v) if _plain(v[k]))
    elif isinstance(v, list):
        v = " ".join(map(_plain, v))
    return " ".join(str("" if v is None else v).casefold().split())


def words(title: str, body: dict | None) -> dict[str, str]:
    """A hash of each thing a finding says, by field; one that says nothing is left out."""
    said = {"title": title, **{k: v for k, v in (body if isinstance(body, dict) else {}).items() if k not in NOT_WORDS}}
    return {k: hashlib.sha256(text.encode()).hexdigest()[:16] for k, v in said.items() if (text := _plain(v))}


def older(j: dict | None, title: str, body: dict | None) -> bool:
    """Whether the question in `j` is older than these words: they say something it was not asked of. Saying less is not
    that."""
    return bool(asked(j)) and ASKED_OF in j and not words(title, body).items() <= j[ASKED_OF].items()


def out_of_date(out: BrainOutput) -> bool:
    return older(out.judgment, out.title, out.body)


def repeated(j: dict | None, was: dict[str, str]) -> dict:
    """`j` after a repeat that brought no judgment, over a finding that said `was`."""
    return {ASKED_OF: was, **j} if asked(j) else j or {}


def take_question(keep: BrainOutput, dup: BrainOutput) -> None:
    """On a merge, `keep`, whose own question is out of date or which was never judged, asks the current one of `dup`."""
    j = keep.judgment or {}
    if asked(dup.judgment) and not out_of_date(dup) and (not j or out_of_date(keep)):
        mine = {k: j[k] for k in ("route", "question", ASKED_OF, INSTEAD_OF) if k in j}
        keep.judgment = {**{k: v for k, v in j.items() if k not in mine}, "route": OWNER, "question": asked(dup.judgment),
                         INSTEAD_OF: {"id": dup.pk, "had": mine}}


def give_question_back(keep: BrainOutput, dup: BrainOutput) -> None:
    """Undo `take_question` when `dup` is taken out again, unless `keep` was judged since."""
    j = keep.judgment or {}
    if (j.get(INSTEAD_OF) or {}).get("id") == dup.pk:
        rest = {k: v for k, v in j.items() if k not in ("route", "question", ASKED_OF, INSTEAD_OF)}
        keep.judgment = {**rest, **j[INSTEAD_OF]["had"]}


def _said(j: dict) -> str:
    """What a judgment says: its question when it asks one, else how sure, why and what next."""
    return _plain(asked(j) or {k: j.get(k) for k in ("confidence", "basis", "stakes", "route", "stricter")})


def _replacing(o: BrainOutput) -> dict:
    """What a restatement of `o` replaces: the last judgment a run gave, with the runs that had seen it by then."""
    was = o.judgment or {}
    if REPLACED in was or not was:
        return {REPLACED: was[REPLACED]} if was else {}
    seen = o.sightings if isinstance(o.sightings, list) else []
    runs = {s.get("run") for s in seen if isinstance(s, dict)} | {o.run_id}
    return {REPLACED: {"runs": sorted(r for r in runs if isinstance(r, int)), "said": _said(was)}}


def restated_over(j: dict | None, judged: dict | None, run: BrainRun) -> bool:
    """Whether `judged` is only the judgment `j`, a restatement, replaced, sent again by a `run` that saw it before."""
    was = (j or {}).get(REPLACED)
    return bool(was and judged) and run.pk in was["runs"] and was["said"] == _said(judged)


def shown(j: dict | None) -> dict:
    """A judgment without what is kept only to tell whether its question still stands."""
    return {k: v for k, v in (j or {}).items() if k not in (ASKED_OF, INSTEAD_OF, REPLACED)}


def over(new: dict, was: dict | None) -> dict:
    """`new` in place of `was`, keeping what `was` already had marked and the link of the work on it."""
    was = was or {}
    return {**new, "scored": was.get("scored") or [], "link": new.get("link") or was.get("link") or ""}


def folded(new: dict, was: dict | None) -> dict:
    """A repeat's judgment over the finding's own: the newer view, but a prediction still waiting stays."""
    return {**over(new, was), "prediction": (was or {}).get("prediction") or new["prediction"]}


def restate(out: BrainOutput, data: dict, *, title: str = "", body: dict | None = None) -> BrainOutput:
    """Say an open finding again: its judgment, and any of its words in `body` (a null removes a field). The caller has
    checked the actor may (`findings.actor_may_set`) and records it."""
    from . import findings  # noqa: PLC0415 — cycle: findings -> judgment
    from .emit import MAX_BODY_CHARS, _scrub  # noqa: PLC0415 — cycle, as above

    touched = sorted(set(body or {}) & set(KEPT_IN_BODY))
    if touched:
        raise JudgmentError(f"{', '.join(touched)} is what was read or merged and is not restated")
    if (body or {}).get(outcomes.FIELD) is not None:
        try:
            body = {**body, outcomes.FIELD: outcomes.check_signal(body[outcomes.FIELD])}
        except ValueError as e:
            raise JudgmentError(str(e)) from e
    with transaction.atomic():
        o = BrainOutput.objects.select_for_update().get(pk=out.pk)
        if o.state != BrainOutput.ACTIVE or o.status not in findings.FOLDS_INTO:
            raise JudgmentError(f"output {o.pk} is not open: only an open or accepted one is restated")
        if (body or {}).get("facts") is not None:
            try:
                cited = OutputLineage.objects.filter(output_kind="brain.output", output_id=str(o.pk), cited=True)
                knowledge.check_stated(body, workspaces={o.workspace_id} | wsvc.descendant_slugs({o.workspace_id}),
                                       sources=cited.values_list("source_id", flat=True))
            except ValueError as e:
                raise JudgmentError(str(e)) from e
        before = len(json.dumps(o.body or {}, default=str))
        new = {**(o.body or {}), **_scrub(body or {})}
        o.body = {k: v for k, v in new.items() if v is not None}
        # Measured as `emit` does, and only when this adds to it: a merge can leave a body over the limit already.
        size = len(json.dumps(o.body, default=str))
        if size > MAX_BODY_CHARS and size > before:
            raise JudgmentError(f"the body must stay within {MAX_BODY_CHARS} characters")
        o.title = _scrub(title.strip())[:300] or o.title
        new = over(stated(data), o.judgment)
        # No new claim: the one waiting stays as it was made, or its confidence would be scored as something it wasn't.
        o.judgment = {**new, "prediction": new["prediction"] or (o.judgment or {}).get("prediction"),
                      **_replacing(o)}
        o.checked_at = timezone.now()
        o.save(update_fields=["title", "body", "judgment", "checked_at", "updated_at"])
    knowledge.after_commit(output_ids=[o.pk])
    return o


def _pending(run: BrainRun):
    from . import findings  # noqa: PLC0415 — cycle: findings -> judgment

    return (findings._ours(run, run.scope or None).filter(judgment__has_key="prediction")
            .filter(status__in=(findings.OPEN, findings.ACCEPTED, findings.DONE)))


def due_for(run: BrainRun, *, limit: int = MAX_DUE_IN_CONTEXT, now=None) -> list[dict]:
    """The predictions of this run's learner, subject and workspace whose day has come, oldest first: what it marks."""
    today = (now or timezone.now()).date().isoformat()
    rows = [(o.judgment["prediction"], o) for o in _pending(run) if o.judgment.get("prediction")]
    rows = sorted(((p, o) for p, o in rows if p["check_by"] <= today), key=lambda x: (x[0]["check_by"], x[1].pk))
    return [{"id": o.pk, "title": o.title, "status": o.status, "claim": p["claim"], "check_by": p["check_by"]}
            for p, o in rows[:limit]]


def _from_before(run: BrainRun, out: BrainOutput, sources) -> bool:
    """Whether every one of `sources` this run read is a session begun before `out`'s fix was in. False for an open
    finding, for none, and when one cannot be dated."""
    if out.status != "done" or not sources:
        return False
    began = dict(BrainRunRead.objects.filter(run=run, source__in=sources).values_list("source_id", "source__session__created_at"))
    if missing := sorted(set(sources) - set(began)):
        raise JudgmentError(f"this run did not read source {', '.join(map(str, missing))}")
    fixed = (out.status_at or out.created_at) + GRACE
    return all(at is not None and at <= fixed for at in began.values())


def mark(run: BrainRun, output_id: int, *, held: bool, why: str, because: str, sources=()) -> BrainOutput:
    """Mark the pending prediction of one of this run's own findings as having held or not, and say what showed it. One
    that did not hold reopens a finding whose fix was in place: the problem did not stop (`findings.reopen`), unless
    `sources`, where this run saw it, are all from before that fix: then the claim goes on waiting."""
    from . import findings  # noqa: PLC0415 — cycle: findings -> judgment
    from .emit import _scrub  # noqa: PLC0415 — cycle: emit -> findings -> judgment

    if because not in (HELD if held else MISSED):
        raise JudgmentError(f"because, for one that {'held' if held else 'did not hold'}, is one of: "
                            f"{', '.join(HELD if held else MISSED)}")
    with transaction.atomic():
        o = _pending(run).select_for_update(of=("self",)).filter(pk=output_id).first()
        p = (o.judgment or {}).get("prediction") if o is not None else None
        if not p:
            raise JudgmentError(f"output {output_id} has no prediction waiting to be marked here")
        now = timezone.now()
        if not held and _from_before(run, o, sources):
            again = (max(now, o.status_at or now) + dt.timedelta(days=AGAIN_DAYS)).date()
            o.judgment = {**o.judgment, "prediction": {**p, "check_by": again.isoformat()}}
            o.save(update_fields=["judgment", "updated_at"])
            return o
        if because == "before_fix" and o.status == findings.DONE:
            raise JudgmentError("before_fix: name in `sources` where you saw it. All of them must be sessions that began "
                                "before the fix was in; otherwise say what the miss was")
        marked = {**p, "held": bool(held), "because": because, "why": _scrub(why.strip())[:600], "at": now.isoformat(), "run": run.pk}
        o.judgment = {**o.judgment, "prediction": None, "scored": [*(o.judgment.get("scored") or []), marked][-SCORED_KEPT:]}
        o.save(update_fields=["judgment", "updated_at"])
    facts.prediction_checked(o, held=held, confidence=marked.get("confidence"), at=now)
    return o if held else findings.reopen(o, run, why=marked["why"])


def bands(rows) -> list[dict]:
    """How often each band of confidence was right, over the marked predictions of `rows`, with those still pending."""
    got = [{"low": lo, "high": min(hi, 1.0), "held": 0, "missed": 0, "pending": 0} for lo, hi in BANDS]

    def band(confidence):
        return next(b for b, (lo, hi) in zip(got, BANDS, strict=True) if lo <= float(confidence or 0) < hi)

    for o in rows:
        j = o.judgment or {}
        for s in j.get("scored") or []:
            band(s.get("confidence"))["held" if s.get("held") else "missed"] += 1
        if j.get("prediction"):
            band(j["prediction"].get("confidence"))["pending"] += 1
    return got
